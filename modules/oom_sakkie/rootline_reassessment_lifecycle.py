"""Owner-scoped, delivery-aware read-only ROOTLINE reassessment contract."""

from __future__ import annotations

from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS
import hashlib, html, json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from modules.oom_sakkie.rootline_daily_presentation import (
    compose_daily_rootline_plan, owner_notification_required, SAST, DAILY_PLAN_TIME, _daily_due,
)
from modules.oom_sakkie.rootline_material import (
    rootline_material_digest, rootline_exception_material,
    stable_reassessment, rootline_schedule_material_digest,
)


OWNER_PLAN_FINGERPRINT_VERSION = "rootline_owner_plan_semantics.v5"


def reassess_rootline(*, owner_user_id: str, chat_id: str, trigger: str,
                      specialist_loader: Callable[[], Mapping[str, Any]],
                      state_store: Callable[[str, str, Any], Any], language="en",
                      routine_plan: bool = False, now: datetime | None = None):
    if not owner_user_id or owner_user_id != chat_id or not str(trigger or "").strip():
        return _contained("reassessment_binding_invalid")
    current = specialist_loader()
    if not isinstance(current, Mapping) or current.get("success") is not True:
        return _contained("rootline_reassessment_unavailable")
    material = _material_digest(current)
    operating_date = str(current.get("operating_date") or "")
    result_id = str(current.get("result_id") or "")
    evidence_generation = str(current.get("generation") or current.get("evidence_cutoff") or "")
    observation = _typed_observation(current, owner_user_id, chat_id, material)
    observed = state_store("record_observation", observation["identity"], observation)
    if not isinstance(observed, Mapping) or observed.get("success") is not True:
        return _contained("rootline_reassessment_observation_unproven")
    if routine_plan and not rootline_exception_material(current):
        observed_at = now or datetime.now(timezone.utc)
        if observed_at.tzinfo is None:
            return _contained("rootline_reassessment_clock_invalid")
        local_now = observed_at.astimezone(SAST)
        if local_now.time() < DAILY_PLAN_TIME:
            return {**_result("rootline_reassessment_not_due", material, notify=False),
                "operating_date": operating_date, "next_due_at": _daily_due(local_now).isoformat(),
                "evidence_cutoff": str(current.get("evidence_cutoff") or "")}
    # Later observations or unrelated successes cannot conceal older ambiguity.
    inventory = state_store("load_unresolved", f"{owner_user_id}|{chat_id}",
        {"scope": "operating_day", "operating_date": operating_date})
    if (not isinstance(inventory, Mapping) or inventory.get("complete") is not True
            or not isinstance(inventory.get("packets"), list)
            or inventory.get("contract_version") != "rootline_operating_day_delivery_inventory.v1"
            or inventory.get("scope") != {"kind": "operating_day", "operating_date": operating_date, "complete": True}
            or not isinstance(inventory.get("global_history"), Mapping)
            or inventory["global_history"].get("complete") is not True
            or not isinstance(inventory.get("historical_unresolved_identities"), list)
            or not isinstance(inventory.get("historical_identity_proofs"), Mapping)
            or set(inventory["historical_identity_proofs"]) != set(inventory["historical_unresolved_identities"])):
        return _contained("rootline_reassessment_delivery_inventory_unavailable")
    unresolved = inventory["packets"]
    if any(not _unresolved_binding(row, owner_user_id, chat_id) for row in unresolved):
        return _contained("rootline_reassessment_delivery_inventory_unbound")
    delivered = state_store("load_delivered", f"{owner_user_id}|{chat_id}", None) or {}
    bound = _exact_predecessor_binding(delivered, owner_user_id, chat_id, operating_date)
    language = "af" if str(language).casefold().startswith("af") else "en"
    previous_state = _packet_check_state(delivered) if bound else "unknown"
    actual_state = _current_check_state(current, now=now)
    check_state = previous_state if actual_state == "unknown" else actual_state
    schedule = dict(current)
    schedule.pop("control_observation", None)
    schedule_answer = compose_daily_rootline_plan(schedule, language=language)
    reassessment = _owner_plan_reassessment(current.get("next_reassessment"))
    exceptions = rootline_exception_material(current)
    schedule_fingerprint = _owner_plan_fingerprint(schedule_answer, reassessment, exceptions)
    previous_fingerprint = _packet_schedule_fingerprint(delivered) if bound else ""
    same_schedule = bool(bound and previous_fingerprint
        and previous_fingerprint == schedule_fingerprint
        and (not delivered.get("language") or delivered.get("language") == language))
    if (bound and not same_schedule
            and not delivered.get("owner_plan_reassessment")
            and _delivered_execution_exceptions(delivered) == exceptions
            and (not delivered.get("language") or delivered.get("language") == language)):
        legacy_neutral = {**delivered, "answer": _packet_schedule_answer(delivered)}
        same_schedule = _legacy_volatile_owner_plan_matches(
            legacy_neutral, schedule_answer, reassessment)
    incomplete, safety_notice = _plan_evidence_state(current)
    # An unchanged safety condition does not make unrelated missing plan
    # evidence a new schedule. Keep the confirmed predecessor for that gap.
    unchanged_safety = (incomplete and safety_notice and bound and previous_fingerprint
        and _unchanged_safety_context(current, delivered))
    incomplete_refusal = incomplete and (not safety_notice or unchanged_safety)
    retained_schedule = False
    kind = "plan"
    display = dict(current)
    if check_state == "unconfirmed":
        display["control_observation"] = "unverified"
    answer = compose_daily_rootline_plan(display, language=language)
    if same_schedule:
        if check_state == "unconfirmed" and previous_state != "unconfirmed":
            kind = "control_incident"
            answer = _control_check_notice(kind, language=language)
        elif actual_state == "confirmed" and previous_state == "unconfirmed":
            kind = "control_recovery"
            answer = _control_check_notice(kind, language=language)
        else:
            kind = ""
    # Missing evidence is an observation, not a changed watering plan.
    # Control notices retain last-confirmed context, explicitly not revalidated.
    if incomplete_refusal and bound and previous_fingerprint:
        control_kind = ("control_incident" if check_state == "unconfirmed" and previous_state != "unconfirmed"
            else "control_recovery" if actual_state == "confirmed" and previous_state == "unconfirmed" else "")
        if control_kind:
            kind = control_kind
            schedule_answer = _packet_schedule_answer(delivered)
            schedule_fingerprint = previous_fingerprint
            reassessment = dict(delivered.get("owner_plan_reassessment") or reassessment)
            exceptions = _delivered_execution_exceptions(delivered)
            answer = _control_check_notice(kind, language=language, plan_evidence_incomplete=True)
            incomplete_refusal = False
            retained_schedule = True
    relevant = [row for row in unresolved
                if not str(row.get("operating_date") or "")
                or str(row.get("operating_date")) == operating_date]
    unresolved_ids = sorted(row["identity"] for row in unresolved)
    # Inspect the complete relevant inventory before selecting any retry.
    # Store order is recency, not authority: an older ambiguous or unknown
    # packet must not be bypassed by a newer pending packet.
    compared = [(old, _packet_schedule_fingerprint(old)) for old in relevant]
    matching = [old for old, fingerprint in compared
                if fingerprint == schedule_fingerprint]
    if any(old.get("delivery_state") == "ambiguous" for old in matching):
        return {**_contained("rootline_reassessment_delivery_ambiguous"),
                "unresolved_delivery_identities": unresolved_ids}
    if any(not fingerprint for _, fingerprint in compared):
        return {**_contained("rootline_reassessment_legacy_delivery_unresolved"),
                "unresolved_delivery_identities": unresolved_ids}
    if len(matching) > 1:
        # Several immutable packets for this schedule need reconciliation;
        # arbitrarily choosing one could duplicate another pending send.
        return {**_contained("rootline_reassessment_pending_packet_requires_reconciliation"),
                "unresolved_delivery_identities": unresolved_ids}
    if incomplete_refusal:
        return {**_contained("rootline_reassessment_plan_evidence_incomplete"),
                "unresolved_delivery_identities": unresolved_ids}
    if matching:
        old = matching[0]
        old_kind = str(old.get("notification_kind") or "plan")
        # A legacy pending template may differ only in prose that the current
        # schedule semantics intentionally ignores. It is not a retry when the
        # exact current plan is already confirmed delivered to this recipient.
        # Keep that pending history unresolved; do not claim or reconcile it.
        if (not kind and same_schedule and actual_state == previous_state == check_state == "confirmed"
                and all(row.get("delivery_state") == "pending"
                    and row.get("notification_kind") == "plan" for row in relevant)
                and previous_fingerprint == schedule_fingerprint
                and old.get("delivery_state") == "pending" and old_kind == "plan"
                and delivered.get("notification_kind") == "plan"
                and old.get("control_check_state") == "confirmed"
                and old.get("confirmed_predecessor_identity") == delivered.get("identity")
                and isinstance(delivered.get("provider_message_id"), str)
                and bool(delivered["provider_message_id"].strip())
                and all(old.get(key) == delivered.get(key) == expected for key, expected in (
                    ("owner_user_id", owner_user_id), ("chat_id", chat_id),
                    ("operating_date", operating_date), ("language", language),
                    ("material_digest", material)))
                and all(packet.get("owner_schedule_version") == "rootline_owner_schedule.v1"
                    and isinstance(packet.get("owner_plan_fingerprint_version"), str)
                    and packet["owner_plan_fingerprint_version"] in {
                        "rootline_owner_plan_semantics.v4", OWNER_PLAN_FINGERPRINT_VERSION}
                    for packet in (old, delivered))):
            return {**_result("rootline_reassessment_unchanged", material, notify=False),
                "operating_date": operating_date, "result_id": result_id,
                "evidence_generation": evidence_generation, "next_due_at": _declared_next_due(current),
                "evidence_cutoff": str(current.get("evidence_cutoff") or ""),
                "unresolved_delivery_identities": unresolved_ids}
        if (not kind or old_kind != kind or _packet_check_state(old) != check_state
                or (old.get("language") and old.get("language") != language)):
            return {**_contained("rootline_reassessment_pending_packet_requires_reconciliation"),
                    "unresolved_delivery_identities": unresolved_ids}
        if old_kind == "plan" and (not isinstance(old.get("confirmed_predecessor_identity"), str)
                or (bound and old["confirmed_predecessor_identity"] != delivered["identity"])
                or (not bound and (bool(delivered) or old["confirmed_predecessor_identity"] != ""))
                or old.get("language") != language):
            # A changed/unknown predecessor cannot authorize old pending text
            # as the newest plan. Keep the immutable packet for reconciliation.
            return {**_contained("rootline_reassessment_pending_packet_requires_reconciliation"),
                    "unresolved_delivery_identities": unresolved_ids}
        # The family rail decides proven-unsent retry. Never rewrite a packet.
        return _pending_result(old, unresolved_ids=unresolved_ids)
    if not kind:
        if relevant:
            return {**_contained("rootline_reassessment_prior_delivery_unresolved"),
                    "unresolved_delivery_identities": unresolved_ids}
        return {**_result("rootline_reassessment_unchanged", material, notify=False),
            "operating_date": operating_date, "result_id": result_id,
            "evidence_generation": evidence_generation, "next_due_at": _declared_next_due(current),
            "evidence_cutoff": str(current.get("evidence_cutoff") or ""),
            "unresolved_delivery_identities": unresolved_ids}
    legacy_identity = "OOM-ROOTLINE-REASSESS-" + hashlib.sha256(
        f"{owner_user_id}|{chat_id}|{material}".encode()).hexdigest()[:24].upper()
    historical_proof = inventory["historical_identity_proofs"].get(legacy_identity)
    legacy = state_store("load_identity", legacy_identity,
        {"expected_history": historical_proof} if historical_proof is not None else None) or {}
    if legacy and str(legacy.get("operating_date") or "") == operating_date:
        if legacy.get("delivery_state") == "delivered":
            return _result("rootline_reassessment_replayed_noop", material, notify=False)
        return _contained("rootline_reassessment_legacy_delivery_unresolved")
    if (legacy.get("delivery_state") in {"pending", "ambiguous"}
            and legacy_identity not in inventory["historical_unresolved_identities"]):
        return _contained("rootline_reassessment_legacy_delivery_unresolved")
    # Evidence generation is observation identity, not a reason to resend.
    # A confirmed predecessor distinguishes a genuinely recurring incident.
    predecessor = str(delivered.get("identity") or "") if bound else ""
    binding = "|".join(("notice105", owner_user_id, chat_id, operating_date, language,
                        kind, schedule_fingerprint, check_state, predecessor))
    identity = "OOM-ROOTLINE-REASSESS-" + hashlib.sha256(binding.encode()).hexdigest()[:24].upper()
    packet = {"identity": identity, "owner_user_id": owner_user_id, "chat_id": chat_id,
        "trigger": trigger, "material_digest": material, "result_id": result_id,
        "operating_date": operating_date, "evidence_generation": evidence_generation,
        "evidence_cutoff": str(current.get("evidence_cutoff") or ""),
        "next_reassessment_at": _declared_next_due(current),
        "zones": _typed_zone_projection(current), "answer": answer,
        "owner_plan_fingerprint_version": OWNER_PLAN_FINGERPRINT_VERSION,
        "owner_plan_fingerprint": _owner_plan_fingerprint(answer, reassessment, exceptions),
        "owner_plan_reassessment": reassessment,
        "owner_schedule_version": "rootline_owner_schedule.v1",
        "owner_schedule_answer": schedule_answer,
        "owner_schedule_fingerprint": schedule_fingerprint,
        "schedule_material_digest": rootline_schedule_material_digest(current),
        "notification_kind": kind, "control_check_state": check_state,
        "control_check_evidence": dict(current.get("control_check") or {}),
        "language": language, "confirmed_predecessor_identity": predecessor,
        "unresolved_predecessor_identities": unresolved_ids, "delivery_state": "pending",
        "delivery_inventory_scope": dict(inventory["scope"]),
        "delivery_inventory_history": dict(inventory["global_history"])}
    if retained_schedule:
        packet.update(zones=list(delivered.get("zones") or []),
            owner_schedule_evidence_state="last_confirmed_not_revalidated",
            owner_schedule_evidence_cutoff=str(delivered.get("owner_schedule_evidence_cutoff")
                or delivered.get("evidence_cutoff") or ""))
    recorded = state_store("claim_pending", identity, packet)
    if not isinstance(recorded, Mapping) or recorded.get("success") is not True:
        return _contained("rootline_reassessment_persistence_unproven")
    existing = state_store("load_identity", identity, None) or packet
    if any(str(existing.get(key) or "") != str(packet.get(key) or "")
            for key in ("owner_user_id", "chat_id", "material_digest", "operating_date",
                        "answer", "notification_kind", "language")):
        return _contained("rootline_reassessment_binding_conflict")
    if existing.get("delivery_state") == "delivered":
        return _result("rootline_reassessment_replayed_noop", material, notify=False)
    if existing.get("delivery_state") == "ambiguous":
        return _contained("rootline_reassessment_delivery_ambiguous")
    return {**_pending_result(existing, unresolved_ids=unresolved_ids),
        "status": "rootline_reassessment_changed" if recorded.get("created") is not False
                  else "rootline_reassessment_delivery_pending"}


# Only these exact historical composer lines are normalized for v4 migration.
# New schedule packets are rendered from typed source with generic check state
# separated; no safety/owner/availability/zone text is removed.
_CONTROL_CHECK_LINES = frozenset((
    "⏳ The latest equipment check is unconfirmed; ROOTLINE will check again automatically.",
    "⏳ Die jongste toerustingkontrole is nog onbevestig; ROOTLINE kontroleer weer outomaties.",
))



_PLAN_EVIDENCE_GAPS = frozenset({"weekly_obligation_unavailable", "weekly_obligation_not_current"})


def _plan_evidence_state(current):
    """Use the renderer's typed projection, never stored embedded plan_status."""
    from modules.telemetry.rootline_irrigation_lifecycle import (
        project_zone_plan_status, project_zone_lifecycle, validate_zone_lifecycle)
    recommendations = current.get("recommendations")
    rows = recommendations if isinstance(recommendations, list) else []
    malformed = not isinstance(recommendations, list) or any(not isinstance(row, Mapping) for row in rows)
    grouped = {zone: [row for row in rows if isinstance(row, Mapping) and row.get("subject") == zone]
        for zone in IRRIGATION_ZONE_IDS}
    lifecycles = current.get("irrigation_lifecycle")
    lifecycles = lifecycles if isinstance(lifecycles, Mapping) else {}
    incomplete = malformed or any(len(values) != 1 for values in grouped.values())
    safety_notice = False
    for zone, values in grouped.items():
        # Duplicate/missing rows are incomplete; never silently select one.
        for task in values:
            lifecycle = (validate_zone_lifecycle(lifecycles.get(zone), zone_id=zone)
                or project_zone_lifecycle(zone_id=zone, recommendation=task,
                    evidence_cutoff=current.get("generated_at")))
            status = project_zone_plan_status(task, now=current.get("generated_at"), lifecycle=lifecycle)
            incomplete |= status["state"] == "unknown" and status["reason"] in _PLAN_EVIDENCE_GAPS
            # Existing current control/safety truth outranks plan admission.
            safety_notice |= status["state"] in {"running", "requested", "authorized", "stopped", "stop_pending", "due_blocked"}
    return bool(incomplete), bool(safety_notice)


def _unchanged_safety_context(current, delivered):
    """Conservatively compare typed safety, never infer recovery from a gap."""
    from modules.telemetry.rootline_irrigation_lifecycle import (
        project_zone_plan_status, validate_zone_lifecycle)
    rows = current.get("recommendations")
    prior_rows = delivered.get("zones")
    if not isinstance(rows, list) or not isinstance(prior_rows, list):
        return False
    tasks = {zone: [row for row in rows if isinstance(row, Mapping) and row.get("subject") == zone]
        for zone in IRRIGATION_ZONE_IDS}
    prior = {zone: [row for row in prior_rows if isinstance(row, Mapping) and row.get("zone_id") == zone]
        for zone in IRRIGATION_ZONE_IDS}
    if (any(not isinstance(row, Mapping) for row in rows + prior_rows)
            or any(len(tasks[z]) != 1 or len(prior[z]) != 1 for z in IRRIGATION_ZONE_IDS)):
        return False
    owner_brief = current.get("owner_brief") or {}
    if not isinstance(owner_brief, Mapping) or owner_brief.get("family_fact_needed"):
        return False
    if _owner_plan_fingerprint("context", _owner_plan_reassessment(current.get("next_reassessment")),
            rootline_exception_material(current)) != _owner_plan_fingerprint("context",
            delivered.get("owner_plan_reassessment"), _delivered_execution_exceptions(delivered)):
        return False
    lifecycles = current.get("irrigation_lifecycle") or {}
    if not isinstance(lifecycles, Mapping):
        return False
    projected = {row["zone_id"]: row for row in _typed_zone_projection(current)}
    safety_states = {"Failed", "Started", "Requested", "Authorized"}
    def lifecycle_context(value):
        result = {key: item for key, item in value.items() if key != "plan_status"}
        if result.get("state") != "Completed":
            result.pop("completion_evidence", None)
        return result
    saw_safety = False
    for zone in IRRIGATION_ZONE_IDS:
        task, old = tasks[zone][0], prior[zone][0]
        lifecycle = validate_zone_lifecycle(lifecycles.get(zone), zone_id=zone)
        previous = validate_zone_lifecycle(old.get("lifecycle"), zone_id=zone)
        if not lifecycle or not previous:
            return False
        status = project_zone_plan_status(task, now=current.get("generated_at"), lifecycle=lifecycle)
        if lifecycle["state"] in safety_states:
            # Task-only containment/manual changes lack a complete predecessor
            # in the existing packet. Leave those on the normal notice path.
            if (any(task.get(k) for k in ("contained_parent_jobs", "stale_incomplete_parent_jobs", "owner_skip"))
                    or task.get("live_adjustment_reason") == "owner_automatic_start_paused"
                    or lifecycle_context(lifecycle) != lifecycle_context(previous)
                    or task.get("planned_duration_minutes") != old.get("planned_duration_minutes")
                    or task.get("preferred_window") != old.get("feasible_window")
                    or task.get("planned_start_at") or task.get("planned_end_at")):
                return False
            saw_safety = True
        elif status["state"] == "unknown" and status["reason"] in _PLAN_EVIDENCE_GAPS:
            if previous["state"] in safety_states:
                return False
        else:
            # The old packet lacks full current-obligation and slot inputs.
            # Only independently bound completion can be compared without them.
            if status["state"] != "completed" or previous["state"] != "Completed":
                return False
            fresh_zone = {**projected[zone], "lifecycle": lifecycle_context(lifecycle)}
            old_zone = {**old, "lifecycle": lifecycle_context(previous)}
            if fresh_zone != old_zone:
                return False
    return saw_safety


def _packet_check_state(packet):
    state = packet.get("control_check_state")
    if state in {"confirmed", "unconfirmed", "unknown"}:
        return state
    return "unconfirmed" if any(line.strip() in _CONTROL_CHECK_LINES
        for line in str(packet.get("answer") or "").splitlines()) else "unknown"


def _current_check_state(current, *, now=None):
    if current.get("control_observation") in {"unverified", "deadline_deferred"}:
        return "unconfirmed"
    proof = current.get("control_check")
    if (not isinstance(proof, Mapping) or proof.get("contract_version") != "rootline_control_check.v1"
            or proof.get("source") != "scheduled_rootline_supervision"
            or proof.get("success") is not True or not str(proof.get("status") or "")
            or not str(current.get("result_id") or "")
            or str(proof.get("result_id") or "") != str(current.get("result_id") or "")):
        return "unknown"
    try:
        at = datetime.fromisoformat(str(proof.get("observed_at") or "").replace("Z", "+00:00"))
        clock = now or datetime.now(timezone.utc)
        if at.tzinfo is None or clock.tzinfo is None or not 0 <= (clock-at).total_seconds() <= 300:
            return "unknown"
    except (TypeError, ValueError):
        return "unknown"
    return "confirmed"


def _packet_schedule_answer(packet):
    if not isinstance(packet, Mapping):
        return ""
    answer = str(packet.get("owner_schedule_answer") or "")
    if packet.get("owner_schedule_version") != "rootline_owner_schedule.v1":
        lines = str(packet.get("answer") or "").splitlines()
        neutral = []
        skip_blank = False
        for line in lines:
            if line.strip() in _CONTROL_CHECK_LINES:
                skip_blank = True
                continue
            if skip_blank and not line.strip():
                skip_blank = False
                continue
            skip_blank = False
            neutral.append(line)
        answer = "\n".join(neutral)
    return answer


def _packet_schedule_fingerprint(packet):
    answer = _packet_schedule_answer(packet)
    if not answer:
        return ""
    reassessment = packet.get("owner_plan_reassessment")
    if not isinstance(reassessment, Mapping):
        reassessment = _owner_plan_reassessment({"trigger": packet.get("trigger"),
                                                "at": packet.get("next_reassessment_at")})
    return _owner_plan_fingerprint(answer, reassessment, _delivered_execution_exceptions(packet))


def _control_check_notice(kind, *, language, plan_evidence_incomplete=False):
    from modules.oom_sakkie.rootline_activity_presentation import IRRIGATION_URL
    if plan_evidence_incomplete:
        if language == "af":
            text = ("⏳ <b>ROOTLINE · Toerustingkontrole onbevestig</b>\n"
                "ROOTLINE kontroleer weer outomaties." if kind == "control_incident" else
                "✓ <b>ROOTLINE · Outomatiese kontrole voltooi</b>\n"
                "Die jongste toerustingkontrole het geslaag; dit bevestig nie toerusting AAN of AF nie.")
            text += " Die huidige planbewyse is onvolledig; die laaste bevestigde plan is nog nie herbevestig nie."
        else:
            text = ("⏳ <b>ROOTLINE · Equipment check unconfirmed</b>\n"
                "ROOTLINE will check again automatically." if kind == "control_incident" else
                "✓ <b>ROOTLINE · Automatic check completed</b>\n"
                "The latest equipment check completed successfully; this does not confirm equipment ON or OFF.")
            text += " Current plan evidence is incomplete; the last confirmed plan has not been revalidated."
        return text + f'\n<a href="{IRRIGATION_URL}">'+("Huidige plan en uitsonderings" if language == "af" else "Current plan and exceptions")+"</a>"
    if language == "af":
        text = ("⏳ <b>ROOTLINE · Toerustingkontrole onbevestig</b>\n"
                "Die waterprogram het nie verander nie. ROOTLINE kontroleer weer outomaties."
                if kind == "control_incident" else
                "✓ <b>ROOTLINE · Outomatiese kontrole voltooi</b>\n"
                "Die jongste toerustingkontrole het geslaag. Die waterprogram het nie verander nie. "
                "Dit bevestig nie dat toerusting aangeskakel of afgeskakel het nie.")
        return text + f'\n<a href="{IRRIGATION_URL}">Huidige plan en uitsonderings</a>'
    text = ("⏳ <b>ROOTLINE · Equipment check unconfirmed</b>\n"
            "The watering schedule is unchanged. ROOTLINE will check again automatically."
            if kind == "control_incident" else
            "✓ <b>ROOTLINE · Automatic check completed</b>\n"
            "The latest equipment check completed successfully. The watering schedule is unchanged. "
            "This does not confirm equipment ON or OFF.")
    return text + f'\n<a href="{IRRIGATION_URL}">Current plan and exceptions</a>'


def _unresolved_binding(packet, owner, chat):
    return (isinstance(packet, Mapping) and isinstance(packet.get("identity"), str)
        and bool(packet["identity"]) and str(packet.get("owner_user_id") or "") == owner
        and str(packet.get("chat_id") or "") == chat
        and packet.get("delivery_state") in {"pending", "ambiguous"})


def _pending_result(packet, *, unresolved_ids):
    if not str(packet.get("answer") or "") or not str(packet.get("material_digest") or ""):
        return _contained("rootline_reassessment_pending_packet_unbound")
    return {**_result("rootline_reassessment_delivery_pending", packet["material_digest"], notify=True),
        "notification_identity": packet["identity"],
        "operating_date": str(packet.get("operating_date") or ""),
        "result_id": str(packet.get("result_id") or ""),
        "evidence_generation": str(packet.get("evidence_generation") or ""),
        "next_due_at": str(packet.get("next_reassessment_at") or ""),
        "evidence_cutoff": str(packet.get("evidence_cutoff") or ""),
        "notification_kind": str(packet.get("notification_kind") or "plan"),
        "unresolved_delivery_identities": unresolved_ids, "answer": packet["answer"]}


def record_reassessment_delivery(*, identity: str, owner_user_id: str, chat_id: str,
                                 material_digest: str, delivery: Mapping[str, Any],
                                 operating_date: str = "", result_id: str = "",
                                 evidence_generation: str = "",
                                 state_store: Callable[[str, str, Any], Any]):
    if delivery.get("provider_delivery_confirmed") is True and delivery.get("provider_message_id"):
        payload = {"owner_user_id": owner_user_id, "chat_id": chat_id,
                   "material_digest": material_digest,
                   "delivery_state": "delivered",
                   "provider_message_id": str(delivery["provider_message_id"]),
                   "provider_timestamp": str(delivery.get("provider_timestamp") or "")}
        if operating_date:
            payload["operating_date"] = operating_date
        if result_id:
            payload["result_id"] = result_id
        if evidence_generation:
            payload["evidence_generation"] = evidence_generation
        return state_store("mark_delivered", identity, payload)
    if delivery.get("provider_delivery_ambiguous") is True:
        payload = {"owner_user_id": owner_user_id,
            "chat_id": chat_id, "material_digest": material_digest,
            "delivery_state": "ambiguous"}
        if operating_date:
            payload["operating_date"] = operating_date
        if result_id:
            payload["result_id"] = result_id
        if evidence_generation:
            payload["evidence_generation"] = evidence_generation
        return state_store("mark_ambiguous", identity, payload)
    return {"success": False, "status": "delivery_not_proven", "delivery_state": "pending"}


def _result(status, material, *, notify):
    return {"success": True, "status": status, "notify_owner": notify,
            "telegram_sends": 0, "hardware_commands": 0, "writes_farm_data": False,
            "automatic_irrigation_authority": False, "material_digest": material}


def _material_digest(result):
    return rootline_material_digest(result)


def _declared_next_due(result):
    value = result.get("next_reassessment") if isinstance(result, Mapping) else None
    return str((value or {}).get("at") or "") if isinstance(value, Mapping) else ""


def _typed_zone_projection(result):
    rows = []
    recommendations = result.get("recommendations") if isinstance(result, Mapping) else None
    for item in recommendations if isinstance(recommendations, list) else []:
        if not isinstance(item, Mapping) or item.get("subject") not in set(IRRIGATION_ZONE_IDS):
            continue
        decision = {"Recommend": "Run", "Do Not Run": "Not Due", "Hold": "Hold",
                    "Needs Data": "Needs Data"}.get(str(item.get("status") or ""), "Needs Data")
        rows.append({"zone_id": item["subject"], "decision": decision,
            "reason": str(item.get("reason") or "Canonical reason unavailable."),
            "planned_duration_minutes": item.get("planned_duration_minutes"),
            "feasible_window": item.get("preferred_window"),
            "lifecycle": dict(((result.get("irrigation_lifecycle") or {}).get(
                item["subject"]) or {}))})
    return sorted(rows, key=lambda row: row["zone_id"])


def _typed_observation(current, owner_user_id, chat_id, material):
    operating_date = str(current.get("operating_date") or "")
    evidence_generation = str(current.get("generation") or current.get("evidence_cutoff") or "")
    evidence_cutoff = str(current.get("evidence_cutoff") or "")
    result_id = str(current.get("result_id") or "")
    # Material identity deliberately controls owner notification suppression, while
    # observation identity also versions the canonical evidence snapshot.  Thus a
    # fresher unchanged decision is visible to owner status without being announced.
    identity_material = "|".join((owner_user_id, chat_id, operating_date, material,
                                  evidence_generation, evidence_cutoff, result_id))
    identity = "OOM-ROOTLINE-OBS-" + hashlib.sha256(identity_material.encode()).hexdigest()[:24].upper()
    return {"identity": identity, "owner_user_id": owner_user_id, "chat_id": chat_id,
        "operating_date": operating_date, "material_digest": material,
        "result_id": result_id,
        "evidence_generation": evidence_generation,
        "evidence_cutoff": evidence_cutoff,
        "next_reassessment_at": _declared_next_due(current),
        "zones": _typed_zone_projection(current), "delivery_state": "observation_only"}


def _contained(status):
    return {"success": False, "status": status, "notify_owner": False,
            "telegram_sends": 0, "hardware_commands": 0, "writes_farm_data": False,
            "automatic_irrigation_authority": False}


def _exact_predecessor_binding(delivered, owner_user_id, chat_id, operating_date):
    return (str(delivered.get("delivery_state") or "") == "delivered"
            and str(delivered.get("provider_message_id") or "") != ""
            and str(delivered.get("owner_user_id") or "") == owner_user_id
            and str(delivered.get("chat_id") or "") == chat_id
            and str(delivered.get("operating_date") or "") == operating_date
            and str(delivered.get("identity") or "") != "")


def _stable_owner_plan(value):
    lines = []
    raw_lines = str(value or "").splitlines()
    # The existing input incident/recovery rail owns these observations. They
    # remain in the delivered plan text, but do not change the watering plan.
    # Only the renderer's closed header grammar is neutralized, including for
    # old immutable packets; unknown prose and all zone/safety text stay material.
    input_header = bool(raw_lines and raw_lines[0].startswith("<b>🌿 ROOTLINE · "))
    for raw in raw_lines:
        line = " ".join(raw.split())
        if re.match(r"(?:•|✅)\s*<b>[ABCE] (?:Camp|Kamp):", line):
            input_header = False
        if input_header and _transient_input_header(line):
            continue
        folded = line.casefold()
        if (folded.startswith("<b>next automatic reassessment")
                or folded.startswith("<b>volgende outomatiese herbeoordeling")
                or folded.startswith("next check:") or folded.startswith("volgende kontrole:")):
            # Only an explicitly approximate HH:MM clock token is volatile.
            # Keep the line, language, reassessment mode, conditions and any
            # fixed/deadline wording in the semantic identity.
            line = re.sub(r"\b(around|omtrent)\s+\d{1,2}:\d{2}\b",
                          r"\1 <volatile-clock>", line,
                          flags=re.IGNORECASE)
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip()


def _transient_input_header(line):
    """Recognize only complete sentences emitted by input_health_text/credit."""
    if not line:
        return False
    from modules.telemetry.weather_service import FORECAST_ATTRIBUTION
    providers = "(?:" + "|".join(re.escape(item[0]) for item in FORECAST_ATTRIBUTION.values()) + ")"
    day = r"(?:[0-3][0-9] [A-Z][a-z]{2}|unknown date|onbekende datum)"
    # Links are display attribution, never authority. Unknown linked names do
    # not match the closed provider names below and therefore remain material.
    plain = html.unescape(re.sub(r'<a href="https://[^"<>]+">([^<>]+)</a>', r"\1", line))
    sentences = (
        r"The latest weather, power and forecast inputs could not be verified\.",
        r"Current local weather readings are unavailable\.",
        r"Current battery, solar and grid conditions are unavailable\.",
        rf"The forecast for {day} is available from (?:the backup source|{providers} \(backup\))\.",
        rf"The nightly forecast acquisition for {day} failed; older data is not fresh\.",
        rf"The nightly forecast for {day} is (?:unconfirmed|still being acquired)\.",
        rf"Forecast by {providers}\.",
        r"Die jongste weer-, krag- en voorspellingslesings kon nie bevestig word nie\.",
        r"Huidige plaasweerlesings is nie beskikbaar nie\.",
        r"Huidige battery-, sonkrag- en netwerktoestande is nie beskikbaar nie\.",
        rf"Die voorspelling vir {day} is deur (?:die rugsteunbron|{providers} \(rugsteun\)) beskikbaar\.",
        rf"Die nagtelike voorspellingsverkryging vir {day} het misluk; ou data is nie vars nie\.",
        rf"Die nagtelike voorspelling vir {day} is nog onbevestig\.",
        rf"Die nagtelike voorspelling vir {day} word nog verkry\.",
        rf"Weervoorspelling deur {providers}\.",
    )
    sentence = "(?:" + "|".join(sentences) + ")"
    return re.fullmatch(sentence + r"(?:\s+" + sentence + r")*", plain) is not None


def _owner_plan_fingerprint(value, reassessment=None, execution_exceptions=None):
    stable = _stable_owner_plan(value)
    if not stable:
        return ""
    # The delivery identity is primarily the rendered owner-visible plan.
    # Known moving-schedule modes may churn internal trigger/reason tokens, but
    # bounded/fixed modes retain their exact structured deadline. Safety and
    # recovery commands remain material in every mode.
    structured = dict(reassessment or {})
    if str(structured.get("trigger") or "") in {
            "canonical_plan_reassessment", "durable_backend_schedule",
            "new_canonical_evidence", "new_canonical_evidence_or_next_read",
            "refresh_missing_or_stale_evidence"}:
        structured = {key: structured[key] for key in (
            "automatic_command", "recovery_if_window_is_missed") if key in structured}
    material = {"version": OWNER_PLAN_FINGERPRINT_VERSION, "owner_text": stable,
                "reassessment": structured}
    if execution_exceptions:
        material["execution_exceptions"] = execution_exceptions
    return hashlib.sha256(json.dumps(material, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


def _delivered_owner_plan_fingerprint(delivered):
    version = str(delivered.get("owner_plan_fingerprint_version") or "")
    fingerprint = str(delivered.get("owner_plan_fingerprint") or "")
    if version == OWNER_PLAN_FINGERPRINT_VERSION and len(fingerprint) == 64:
        return fingerprint
    # Exact historical pending packets already preserve the delivered owner
    # text. Derive the same versioned semantic identity for the one-time
    # transition without weakening recipient/date/provider binding.
    reassessment = delivered.get("owner_plan_reassessment")
    if not isinstance(reassessment, Mapping):
        reassessment = _owner_plan_reassessment({
            "trigger": delivered.get("trigger"),
            "at": delivered.get("next_reassessment_at"),
        })
    return _owner_plan_fingerprint(delivered.get("answer"), reassessment,
        _delivered_execution_exceptions(delivered))


def _delivered_execution_exceptions(delivered):
    rows = delivered.get("zones") if isinstance(delivered, Mapping) else None
    if not isinstance(rows, list):
        return []
    return rootline_exception_material({"irrigation_lifecycle": {
        row.get("zone_id"): row.get("lifecycle") for row in rows
        if isinstance(row, Mapping) and isinstance(row.get("zone_id"), str)}})


def _owner_plan_reassessment(value):
    result = stable_reassessment(value)
    return dict(result) if isinstance(result, Mapping) else {}


def _legacy_volatile_owner_plan_matches(delivered, current_answer, current_reassessment):
    """One-way compatibility for an exact delivered pre-v3 moving-clock packet."""
    if (not isinstance(delivered, Mapping)
            or isinstance(delivered.get("owner_plan_reassessment"), Mapping)
            or str(current_reassessment.get("trigger") or "") not in {
                "canonical_plan_reassessment", "durable_backend_schedule",
                "new_canonical_evidence", "new_canonical_evidence_or_next_read",
                "refresh_missing_or_stale_evidence"}):
        return False
    delivered_answer = _stable_owner_plan(delivered.get("answer"))
    current = _stable_owner_plan(current_answer)
    return bool(delivered_answer and delivered_answer == current)
