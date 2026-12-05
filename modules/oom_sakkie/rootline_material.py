"""Stable owner-visible ROOTLINE decision material shared by daily/change rails."""

from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS
import hashlib
import json
import re
from typing import Any, Mapping
from modules.telemetry.rootline_irrigation_lifecycle import (
    validate_zone_lifecycle, validated_shutdown_exceptions,
)


def rootline_material_digest(result: Mapping[str, Any]) -> str:
    lifecycles = result.get("irrigation_lifecycle")
    lifecycles = lifecycles if isinstance(lifecycles, Mapping) else {}
    recommendations = []
    for row in result.get("recommendations") or ():
        if not isinstance(row, Mapping):
            continue
        subject = str(row.get("subject") or "")
        # The standalone owner plan renders only supported irrigation zones.
        # Hidden borehole, power and fertilizer recommendation churn must not
        # manufacture a visibly identical Telegram plan every reassessment.
        if subject not in set(IRRIGATION_ZONE_IDS):
            continue
        lifecycle = lifecycles.get(subject)
        lifecycle = lifecycle if isinstance(lifecycle, Mapping) else {}
        item = {key: _normal(row.get(key)) for key in
                ("subject", "status", "recommendation", "preferred_window",
                 "planned_duration_minutes", "planned_start_at", "planned_end_at")}
        item["lifecycle_state"] = _normal(lifecycle.get("state"))
        item["verified_completion"] = _verified_completion(lifecycle, subject)
        if lifecycle.get("acceptance_mode") == "command_accepted" or (lifecycle.get("completion_evidence") or {}).get("command_job_completed") is True:
            item["command_programme_completed"] = (lifecycle.get("completion_evidence") or {}).get("command_job_completed") is True
        item["owner_reason"] = owner_reason_material(row.get("reason"))
        recommendations.append(item)
    recommendations.sort(key=lambda row: (str(row.get("subject") or ""),
                                           str(row.get("status") or row.get("recommendation") or "")))
    selected = {"recommendations": recommendations,
        "next_reassessment": stable_reassessment(result.get("next_reassessment")),
        "owner_question": _owner_question((result.get("owner_brief") or {}).get("family_fact_needed"))}
    if result.get("control_observation") in {"unverified", "deadline_deferred"}:
        selected["control_observation"] = result["control_observation"]
    exceptions = rootline_exception_material(result)
    if exceptions:
        selected["execution_exceptions"] = exceptions
    return hashlib.sha256(json.dumps(selected, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def rootline_exception_material(result):
    lifecycles = result.get("irrigation_lifecycle") if isinstance(result, Mapping) else None
    if not isinstance(lifecycles, Mapping):
        return []
    return [item for zone in IRRIGATION_ZONE_IDS
            for item in validated_shutdown_exceptions(
                validate_zone_lifecycle(lifecycles.get(zone), zone_id=zone), zone_id=zone)
            if item.get("controller_off_verified") is not True]


def stable_reassessment(value):
    if not isinstance(value, Mapping):
        return value
    trigger = str(value.get("trigger") or "")
    stable = {key: _normal(value.get(key)) for key in (
        "trigger", "reason", "also_on", "recovery_if_window_is_missed", "automatic_command"
    ) if key in value}
    if trigger not in {
        "canonical_plan_reassessment",
        "durable_backend_schedule",
        "new_canonical_evidence",
        "new_canonical_evidence_or_next_read",
        "refresh_missing_or_stale_evidence",
    } and "at" in value:
        stable["at"] = value.get("at")
    return stable


def _normal(value):
    return " ".join(value.split()) if isinstance(value, str) else value


def _owner_question(value):
    text = _normal(value) if isinstance(value, str) else value
    if isinstance(text, str) and text.casefold().rstrip(".") in {
            "no owner fact is required now", "no owner action is required now",
            "none", "nothing", "n/a"}:
        return ""
    return text


def _verified_completion(lifecycle, subject):
    if lifecycle.get("state") != "Completed":
        return False
    evidence = lifecycle.get("completion_evidence")
    if not isinstance(evidence, Mapping) or str(evidence.get("zone_id") or "") != subject:
        return False
    shutdown = evidence.get("shutdown_evidence")
    return (evidence.get("shutdown_verified") is True
            and (evidence.get("objective_satisfied") is True
                 or evidence.get("qualifies_as_completed_watering") is True)
            and isinstance(shutdown, Mapping)
            and shutdown.get("authoritative") is True
            and str(shutdown.get("state") or "").upper() == "OFF")


def owner_reason_material(value):
    """Preserve meaningful owner reason changes while collapsing backend tokens."""
    text = _normal(str(value or "")).strip()
    if (not text or text.casefold() in {
            "now_after_fresh_execution_revalidation", "zone_decision_not_run_now",
            "durable_zone_containment", "durable_parent_job_deferred"}
            or re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", text) is not None):
        return "canonical_decision_reason"
    return text.casefold().rstrip(".")[:300]


def rootline_schedule_material_digest(result: Mapping[str, Any]) -> str:
    """Schedule comparison only; generic check incidents retain a separate identity.

    Do not alter the historical material digest or any typed shutdown/input,
    owner-decision, lifecycle or planning content. Only the generic reporting
    check warning is handled separately by the existing reassessment rail.
    """
    schedule = dict(result)
    schedule.pop("control_observation", None)
    return rootline_material_digest(schedule)
