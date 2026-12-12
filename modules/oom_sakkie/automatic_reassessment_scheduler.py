"""Durable, authority-free ownership for scheduled specialist reassessments."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

SAST = ZoneInfo("Africa/Johannesburg")
CONTRACT_VERSION = "oom_sakkie_reassessment_schedule.v1"
SCHEDULER_IDENTITY = "ALERT-POWER-BACKEND-DELIVERY:OOM-SAKKIE-REASSESSMENT"
ENABLED_SPECIALISTS = frozenset({"ROOTLINE"})
CADENCE_MINUTES = 1
MAX_CLOCK_DRIFT = timedelta(minutes=5)
MAX_MISSED_RUN_AGE = timedelta(minutes=5)


def safe_daily_plan_diagnostics(result):
    """Persist finite diagnostic labels only; never exception messages."""
    allowed = {
        "daily_plan_stage": {"not_started", "evidence_load", "receipt_generation", "receipt_readback"},
        "daily_plan_status": {"rootline_manager_observation_recovery_failed",
            "manager_observation_recovery_read_failed", "manager_observation_recovery_binding_invalid",
            "observation_write_authority_denied", "owner_observation_binding_invalid",
            "duplicate_water_observation_ambiguous", "canonical_observation_write_failed",
            "canonical_observation_readback_mismatch", "water_energy_plan_append_failed",
            "canonical_plan_append_failed", "canonical_plan_readback_mismatch",
            "canonical_evidence_unavailable", "owner_identity_required",
            "unsafe_or_invalid_plan", "database_not_configured",
            "saved_daily_program_unavailable", "daily_program_revision_unavailable",
            "water_energy_schema_unavailable", "no_current_water_energy_plan",
            "nightly_forecast_missing_new_starts_held",
            "canonical_program_history_unavailable_new_starts_held",
            "saved_daily_program_missing_new_starts_held",
            "scheduled_reassessment_evidence_unavailable",
            "scheduled_reassessment_evidence_cutoff_unproven",
            "scheduled_reassessment_evidence_after_cutoff",
            "reporting_preparation_not_admitted"},
        "daily_plan_error_type": {"RootlineCycleDeadlineExceeded", "RootlineReadGroupDeadlineExceeded", "TimeoutError",
            "RuntimeError", "ValueError", "TypeError", "ConnectionError", "OperationalError"},
    }
    from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
    diagnostics = {}
    try:
        if result.get("daily_plan_failure") is not None:
            diagnostics["daily_plan_failure"] = sanitize_failure(result["daily_plan_failure"])
    except Exception:
        pass
    return {**{key: (value if isinstance(value, str) and value in labels else "other")
        for key, labels in allowed.items() if (value := result.get(key)) not in (None, "")},
        **diagnostics}


def safe_plan_delivery_diagnostics(result):
    """Keep the actual family refusal instead of only a generic plan failure."""
    value = result.get("plan_delivery_underlying_status")
    if not value:
        return {}
    allowed = {"family_message_cycle_deadline_deferred", "family_message_delivered",
        "family_message_delivery_contained", "family_message_delivery_ambiguous",
        "family_message_provider_confirmed_receipt_unavailable", "family_message_card_updated",
        "family_message_visible_text_required", "recipient_language_render_unrecognized",
        "rootline_reassessment_unchanged", "rootline_reassessment_replayed_noop",
        "rootline_reassessment_delivery_ambiguous", "rootline_reassessment_persistence_unproven",
        # These finite lifecycle refusals/replay results precede or replace provider
        # delivery. Preserve their diagnostic identity without changing recovery.
        'rootline_reassessment_plan_evidence_incomplete',
        'rootline_reassessment_unavailable',
        'rootline_reassessment_observation_unproven',
        'rootline_reassessment_clock_invalid',
        'rootline_reassessment_delivery_inventory_unavailable',
        'rootline_reassessment_delivery_inventory_unbound',
        'rootline_reassessment_legacy_delivery_unresolved',
        'rootline_reassessment_pending_packet_requires_reconciliation',
        'rootline_reassessment_prior_delivery_unresolved',
        'rootline_reassessment_binding_conflict',
        'rootline_reassessment_not_due',
        'rootline_reassessment_changed',
        'rootline_reassessment_delivery_pending',
        'rootline_reassessment_pending_packet_unbound',
        'family_message_immutable_card_binding_conflict',
        'family_message_immutable_card_replayed_noop',
        'family_message_provider_replay_binding_unavailable',
        'family_message_provider_replay_binding_conflict',
        'family_message_completion_replayed_noop',
        'family_message_provider_replay_noop',
        'family_message_replayed_noop',
        'family_message_notification_ambiguous',
        'family_message_update_delivery_ambiguous',
        'family_message_update_contained',
        'family_message_completion_card_updated',
        'family_message_notification_contained',
        'family_message_notification_provider_confirmed_receipt_unavailable',
        'family_message_card_updated_and_notified',
    }
    return {"plan_delivery_underlying_status": value if isinstance(value, str)
        and value in allowed else "other"}


def safe_reporting_diagnostics(result):
    """Retain a finite exception class label, never provider text or messages."""
    value = result.get("error_type")
    if value is None or value == "":
        return {}
    allowed = {"RootlineCycleDeadlineExceeded", "RootlineConnectionDeadlineExceeded",
        "TimeoutError", "RuntimeError", "ValueError", "TypeError", "AttributeError",
        "KeyError", "NameError", "UnboundLocalError", "ImportError", "ModuleNotFoundError",
        "ConnectionError", "OperationalError", "InterfaceError", "DatabaseError",
        "ProgrammingError", "IntegrityError", "QueryCanceled", "UndefinedTable",
        "UndefinedColumn", "AssertionError"}
    return {"error_type": value if isinstance(value, str) and value in allowed else "other"}


REPORT_RECOVERY_VERSION = "rootline_idle_report_recovery.v1"


def report_recovery_source(value, *, now=None, target_due=None):
    """Only a proven reporting deadline permits one later idle recovery turn."""
    if (not isinstance(value, Mapping) or value.get("specialist") != "ROOTLINE"
            or value.get("scheduler_identity") != SCHEDULER_IDENTITY
            or value.get("status") != "contained" or value.get("report_work_due") is not True
            or value.get("report_recovery")
            or not (value.get("daily_plan_stage") == "evidence_load" or (
                value.get("daily_plan_stage") == "not_started"
                and value.get("daily_plan_status") == "reporting_preparation_not_admitted"
                and value.get("daily_plan_error_type") == "RootlineCycleDeadlineExceeded"
                and value.get("report_effects_unknown") is False))
            or value.get("daily_plan_error_type") not in {
                "RootlineCycleDeadlineExceeded", "RootlineReadGroupDeadlineExceeded"}
            or value.get("terminal_outcome") not in {
                "scheduled_rootline_reporting_deadline_deferred", "scheduled_rootline_plan_evidence_unavailable"}):
        return None
    identity, receipt = value.get("schedule_identity"), value.get("invocation_receipt")
    due = _parse(value.get("due_at"))
    if not due or not isinstance(identity, str) or not isinstance(receipt, str):
        return None
    expected_identity = f"OOM-SCHEDULE-ROOTLINE-{_bucket(due).strftime('%Y%m%dT%H%M%S%z')}"
    expected_receipt = hashlib.sha256(f"{CONTRACT_VERSION}|{SCHEDULER_IDENTITY}|ROOTLINE|{_bucket(due).isoformat()}".encode()).hexdigest()
    if identity != expected_identity or receipt != expected_receipt:
        return None
    if now is not None or target_due is not None:
        invoked = _parse(value.get("invoked_at"))
        if (now is None or target_due is None or invoked is None
                or not timedelta(0) <= now-invoked <= MAX_MISSED_RUN_AGE
                or _bucket(due) >= _bucket(target_due)
                or due.astimezone(SAST).date() != target_due.astimezone(SAST).date()):
            return None
    return {"source_identity": identity, "source_receipt": receipt}


def report_recovery_binding(source, identity, receipt):
    return {"version": REPORT_RECOVERY_VERSION, **source,
        "target_identity": identity, "target_receipt": receipt,
        "mode": "idle_report_recovery"}


def run_due_reassessment(*, payload: Mapping[str, Any], invoke: Callable[[], Mapping[str, Any]],
                         store: Callable[[str, str, Any], Any], now: datetime | None = None,
                         recover_delivery: Callable[[], Mapping[str, Any]] | None = None,
                         invoke_not_due: Callable[[], Mapping[str, Any]] | None = None,
                         invoke_owned_duties: Callable[[], Mapping[str, Any]] | None = None,
                         invoke_report_recovery: Callable[[], Mapping[str, Any]] | None = None):
    """Claim and run one due bucket. This contract grants no operational authority."""
    now = _aware(now or datetime.now(timezone.utc))
    specialist = str(payload.get("specialist") or "").upper()
    scheduler = str(payload.get("scheduler_identity") or "")
    due = _parse(payload.get("due_at"))
    cutoff = _parse(payload.get("evidence_cutoff"))
    if scheduler != SCHEDULER_IDENTITY or specialist not in ENABLED_SPECIALISTS or not due or not cutoff:
        return _contained("scheduled_reassessment_binding_invalid")
    if (cutoff > now + MAX_CLOCK_DRIFT or due > now + MAX_CLOCK_DRIFT
            or now - due > MAX_MISSED_RUN_AGE):
        return _contained("scheduled_reassessment_not_due")
    bucket = _bucket(due)
    identity = f"OOM-SCHEDULE-{specialist}-{bucket.strftime('%Y%m%dT%H%M%S%z')}"
    digest = hashlib.sha256(
        f"{CONTRACT_VERSION}|{scheduler}|{specialist}|{bucket.isoformat()}".encode()
    ).hexdigest()
    prior_identity = store("load_schedule", identity, None) or {}
    if prior_identity.get("status") in {"completed", "contained"}:
        recovered = (dict(recover_delivery() or {})
            if recover_delivery and prior_identity.get("report_work_due") is not False else {})
        if recovered and recovered.get("status") not in {
                "no_reassessable_mixer_presence", "protected_delivery_terminal_noop"}:
            return {**recovered, "schedule_identity": identity,
                "invocation_receipt": digest, "terminal_outcome": prior_identity["status"]}
        return {**_safe("scheduled_reassessment_replayed_noop"), "schedule_identity": identity,
                "invocation_receipt": digest, "terminal_outcome": prior_identity["status"]}
    cadence_error = ""
    try:
        latest = store("load_latest_outcome", specialist, None) or {}
    except Exception as exc:
        # Only this optional reporting read may degrade to owned-duty work.
        # Claim, binding and readback failures must never authorize a callback.
        latest = None
        cadence_error = safe_reporting_diagnostics({"error_type": type(exc).__name__})["error_type"]
    cadence_unavailable = latest is None
    owned_due = _parse(latest.get("next_due_at")) if latest is not None else None
    reports_due = not cadence_unavailable and not (owned_due and now < owned_due
        and not _current_bucket_second_offset(now, owned_due))
    if cadence_unavailable and invoke_owned_duties is None:
        return {**_contained("scheduled_reassessment_cadence_unavailable"),
            "cadence_unavailable": True, "cadence_error_type": cadence_error,
            "report_work_due": False}
    if not cadence_unavailable and not reports_due and invoke_not_due is None:
        return {**_safe("scheduled_reassessment_not_yet_due"),
                "next_due_at": owned_due.astimezone(SAST).isoformat()}
    record = {"contract_version": CONTRACT_VERSION, "schedule_identity": identity,
              "scheduler_identity": scheduler, "specialist": specialist,
              "due_at": bucket.isoformat(), "evidence_cutoff": cutoff.isoformat(),
              "invoked_at": now.isoformat(), "invocation_receipt": digest,
              "status": "claimed", "terminal_outcome": "",
              "report_work_due": bool(reports_due)}
    if cadence_unavailable:
        record.update(cadence_unavailable=True, cadence_error_type=cadence_error)
    recovery_source = (report_recovery_source(latest, now=now, target_due=bucket) if reports_due and invoke_report_recovery is not None else None)
    if recovery_source:
        record["report_recovery_candidate"] = report_recovery_binding(recovery_source, identity, digest)
    claimed = store("claim_schedule", identity, record)
    if not isinstance(claimed, Mapping) or claimed.get("success") is not True:
        return _contained("scheduled_reassessment_claim_unproven")
    existing = store("load_schedule", identity, None)
    if not isinstance(existing, Mapping) or existing.get("invocation_receipt") != digest:
        return _contained("scheduled_reassessment_binding_conflict")
    if claimed.get("created") is False:
        if existing.get("status") in {"completed", "contained"}:
            return {**_safe("scheduled_reassessment_replayed_noop"), "schedule_identity": identity,
                    "invocation_receipt": digest, "terminal_outcome": existing.get("status")}
        recovered = (dict(recover_delivery() or {})
            if recover_delivery and existing.get("report_work_due") is not False else {})
        if recovered:
            return {**recovered, "schedule_identity": identity,
                "invocation_receipt": digest, "terminal_outcome": "claimed"}
        return {**_safe("scheduled_reassessment_claim_interrupted"),
            "success": False, "schedule_identity": identity,
            "invocation_receipt": digest, "terminal_outcome": "claimed"}
    recovery_binding = existing.get("report_recovery")
    if recovery_binding is not None and (not recovery_source or recovery_binding != report_recovery_binding(recovery_source, identity, digest)):
        return _contained("scheduled_report_recovery_binding_unproven")
    record.pop("report_recovery_candidate", None)
    if recovery_binding is not None:
        record["report_recovery"] = dict(recovery_binding)
    try:
        # The optional callback advances control under the same minute claim,
        # including eligible starts and device planning, without running reports.
        callback = (invoke_report_recovery if recovery_binding is not None else
            invoke_owned_duties if cadence_unavailable else (invoke if reports_due else invoke_not_due))
        result = dict(callback() or {})
    except Exception:
        result = _contained("scheduled_reassessment_specialist_failure")
    # Managed control uses effects_unknown; keep that uncertainty in the
    # durable provider field for both report-due and intervening minute ticks.
    # Reporting uncertainty is independent and must not imply provider effects.
    result["provider_effects_unknown"] = (result.get("provider_effects_unknown") is True
        or result.get("effects_unknown") is True)
    terminal = "completed" if result.get("success") is True else "contained"
    # A control-only outcome preserves the reporting due time exactly. The
    # existing minute scheduler can claim the next control pass without
    # accelerating reports or adding another timer/queue.
    next_due = (_next_due(now, result) if reports_due else
        owned_due.astimezone(SAST) if owned_due is not None else None)
    safety_next = (_bucket(now.astimezone(SAST)) + timedelta(minutes=CADENCE_MINUTES)).isoformat()
    if invoke_not_due is not None or invoke_owned_duties is not None:
        result["supervision_next_due_at"] = safety_next
    if cadence_unavailable:
        result.update(cadence_unavailable=True, cadence_error_type=cadence_error,
            report_work_due=False)
    outcome = {**record, "status": terminal, "terminal_outcome": str(result.get("status") or terminal),
               "material_digest": str(result.get("material_digest") or ""),
               "execution_status": str(result.get("execution_status") or ""),
               "active_supervision_status": str(result.get("active_supervision_status") or ""),
               "managed_device_status": str(result.get("managed_device_status") or "")[:100],
               "managed_device_outcomes": _managed_outcomes(result.get("managed_device_result")),
               "supervision_next_due_at": str(result.get("supervision_next_due_at") or ""),
               "report_work_due": bool(reports_due),
               "active_supervision_write_attempted": result.get("active_supervision_write_attempted") is True,
               "provider_effects_unknown": result.get("provider_effects_unknown") is True,
               "report_effects_unknown": result.get("report_effects_unknown") is True,
               "plan_delivery_status": str(result.get("plan_delivery_status") or ""),
               "equipment_notification_status": str(result.get("equipment_notification_status") or ""),
               "fertilizer_commissioning_status": str(
                   result.get("fertilizer_commissioning_status") or ""),
               "next_due_at": next_due.isoformat() if next_due is not None else None, "telegram_sends": int(result.get("telegram_sends") or 0),
               "telegram_edits": int(result.get("telegram_edits") or 0),
               "hardware_commands": int(result.get("hardware_commands") or 0),
               "writes_farm_data": result.get("writes_farm_data", False)}
    from modules.telemetry.rootline_failure_diagnostics import sanitize_auxiliary_rejections
    outcome["auxiliary_admission_rejections"] = sanitize_auxiliary_rejections(
        result.get("auxiliary_admission_rejections") or
        (result.get("managed_device_result") or {}).get("auxiliary_admission_rejections"))
    from modules.telemetry.rootline_failure_diagnostics import sanitize_no_send
    outcome.update(sanitize_no_send(result))
    outcome.update(safe_daily_plan_diagnostics(result))
    outcome.update(safe_reporting_diagnostics(result))
    outcome.update(safe_plan_delivery_diagnostics(result))
    from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
    outcome["equipment_notification_failure"] = sanitize_failure(result.get("equipment_notification_failure"))
    controller_status = result.get("controller_notification_status")
    outcome["controller_notification_status"] = (controller_status if isinstance(controller_status, str) and controller_status in {
        "controller_availability_notifications_observed", "controller_availability_notifications_deferred",
        "controller_notifications_deferred"} else "")
    outcome["controller_notifications_confirmed"] = result.get("controller_notifications_confirmed") is True
    outcome["controller_notification_failure"] = sanitize_failure(result.get("controller_notification_failure"))
    if result.get("irrigation_failure"):
        from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
        outcome["irrigation_failure"] = sanitize_failure(result["irrigation_failure"])
    try:
        stored = store("record_outcome", identity, outcome)
    except Exception:
        stored = None
    if not isinstance(stored, Mapping) or stored.get("success") is not True:
        # The specialist may already have stopped equipment. Failed outcome
        # persistence must not rewrite those effects as an authority-free noop.
        return {**result, "success": False, "status": "scheduled_reassessment_outcome_unproven",
            "schedule_identity": identity, "invocation_receipt": digest,
            "terminal_outcome": "claimed", "outcome_recorded": False}
    return {**result, "schedule_identity": identity, "invocation_receipt": digest,
            "terminal_outcome": terminal, "next_due_at": next_due.isoformat() if next_due is not None else None}


def _managed_outcomes(value):
    """Keep finite refusal reasons on the existing schedule outcome, no payloads."""
    pending = [value]
    rows = []
    while pending and len(rows) < 8:
        item = pending.pop(0)
        if not isinstance(item, Mapping):
            continue
        rows.append({key: str(item.get(key) or "")[:100]
            for key in ("managed_device", "status", "error_type")})
        for key in ("recovery_stage", "recovery_reason"):
            if key in item:
                rows[-1][key] = str(item.get(key) or "")[:100]
        from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
        failure = sanitize_failure(item.get("current_failure"))
        if failure:
            rows[-1]["current_failure"] = failure
        if item.get("managed_device") == "eskom":
            rows[-1].update(_eskom_diagnostics(item))
        eskom = item.get("eskom")
        if isinstance(eskom, Mapping):
            pending.insert(0, {"managed_device": "eskom",
                **{key: eskom.get(key) for key in ("status", "error_type", "current_failure",
                    "failure_stage", "readback_status", "decision")}})
        children = item.get("outcomes")
        if isinstance(children, (list, tuple)):
            pending.extend(children[:8])
    return rows


def _eskom_diagnostics(item):
    """Finite decision/failure facts, never provider prose, tokens or payloads."""
    result = {}
    stage = item.get("failure_stage")
    if isinstance(stage, str) and stage in {"history_load", "initial_readback", "claim", "dispatch", "final_readback", "complete"}:
        result["failure_stage"] = stage
    readback = item.get("readback_status")
    if isinstance(readback, str) and readback in {"eskom_switch_readback_unproven", "eskom_switch_readback_verified", "eskom_readback_in_progress",
            "eskom_tuya_plan_renewal_required", "eskom_tuya_access_refused",
            "eskom_readback_configuration_required", "eskom_readback_unavailable"}:
        result["readback_status"] = readback
    decision = item.get("decision")
    if isinstance(decision, Mapping):
        selected = {}
        if isinstance(decision.get("eskom_requested_state"), str) and decision["eskom_requested_state"] in {"ON", "OFF", "UNCHANGED"}:
            selected["eskom_requested_state"] = decision["eskom_requested_state"]
        if type(decision.get("eskom_fresh")) is bool:
            selected["eskom_fresh"] = decision["eskom_fresh"]
        for key in ("eskom_on_soc_pct", "eskom_off_soc_pct"):
            value = decision.get(key)
            if type(value) in {int, float} and 0 <= value <= 100:
                selected[key] = value
        if selected:
            result["decision"] = selected
    return result


def _bucket(value: datetime) -> datetime:
    local = value.astimezone(SAST)
    minute = local.minute - local.minute % CADENCE_MINUTES
    return local.replace(minute=minute, second=0, microsecond=0)


def _current_bucket_second_offset(now: datetime, due: datetime) -> bool:
    """Accept scheduler jitter only at the current canonical bucket edge.

    Durable due times can retain seconds from a prior invocation while the
    recurring cron is minute-aligned.  Without this bounded tolerance, a cron
    that consistently arrives a few seconds before the retained timestamp can
    suppress every later invocation.  A due time in any later minute or bucket
    remains strictly future work.
    """
    local_now = _aware(now).astimezone(SAST)
    local_due = _aware(due).astimezone(SAST)
    bucket = _bucket(local_now)
    return (_bucket(local_due) == bucket
            and local_due.minute == bucket.minute)


def _next_due(now: datetime, result: Mapping[str, Any]) -> datetime:
    raw = result.get("next_due_at")
    parsed = _parse(raw) if raw else None
    if parsed and parsed > now:
        return parsed.astimezone(SAST)
    return _bucket(now.astimezone(SAST)) + timedelta(minutes=CADENCE_MINUTES)


def _parse(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return _aware(parsed)
    except (TypeError, ValueError):
        return None


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _safe(status):
    return {"success": True, "status": status, "notify_owner": False, "telegram_sends": 0,
            "telegram_edits": 0, "hardware_commands": 0, "writes_farm_data": False,
            "automatic_irrigation_authority": False}


def _contained(status):
    return {**_safe(status), "success": False, "terminal_outcome": "contained"}
