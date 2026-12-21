"""Executive brief scheduling and durable outbox preparation."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from modules.charlie.mission_store import _connect, _database_url
from modules.charlie.private_store import stable_id
from modules.charlie.private_executive import (build_executive_plan, build_schedulable_read, compose_executive_reply, run_executive_plan,
    CEO_SCHEDULABLE_READ_RESOURCES, reconcile_ceo_portfolio, render_ceo_portfolio)


def queue_due_private_briefs(*, now=None, database_url=None, connect_factory=None):
    now = now or datetime.now(ZoneInfo("Africa/Johannesburg"))
    queued = []
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    select s.subscription_id,b.telegram_chat_id,s.brief_type,s.local_time,s.timezone
                    from public.charlie_brief_subscriptions s
                    join public.charlie_owner_bindings b on b.binding_id=s.binding_id
                    where s.enabled=true and b.status='active'
                      and (s.last_delivery_date is null or s.last_delivery_date < %(today)s)
                """, {"today": now.date()})
                subscriptions = cursor.fetchall()
                for subscription_id, chat_id, brief_type, local_time, timezone_name in subscriptions:
                    local_now = now.astimezone(ZoneInfo(str(timezone_name or "Africa/Johannesburg")))
                    if local_now.time().replace(tzinfo=None) < local_time:
                        continue
                    plan = build_executive_plan("Give me the morning brief", {"type": "executive_brief", "args": {}, "risk_flags": []}, {})
                    evidence = run_executive_plan(plan, f"BRIEF-{subscription_id}-{local_now.date().isoformat()}")
                    brief_text = compose_executive_reply(plan, evidence)
                    if not evidence or not evidence[0].get("success"):
                        continue
                    outbox_id = stable_id("PRIVATEBRIEF", subscription_id, local_now.date().isoformat())
                    payload = {"private_text": brief_text, "chat_id": str(chat_id), "brief_type": brief_type}
                    cursor.execute("""
                        insert into public.charlie_notification_outbox(outbox_id,idempotency_key,channel,recipient_key,event_type,payload_json)
                        values (%(id)s,%(id)s,'telegram','owner','private_executive_brief',%(payload)s::jsonb)
                        on conflict (outbox_id) do nothing returning outbox_id
                    """, {"id": outbox_id, "payload": json.dumps(payload)})
                    if cursor.fetchall():
                        cursor.execute("update public.charlie_brief_subscriptions set last_delivery_date=%(today)s where subscription_id=%(id)s", {"today": local_now.date(), "id": subscription_id})
                        queued.append(outbox_id)
    except Exception as exc:
        return {"success": False, "status": "private_brief_queue_failed", "error_type": exc.__class__.__name__, "queued": []}, 503
    return {"success": True, "status": "private_briefs_queued", "queued": queued}, 200


def queue_due_private_followups(*, now=None, database_url=None, connect_factory=None):
    """Compatibility entry only; typed tasks require the hosted owner and policy."""
    return {"success": True, "status": "private_followups_hosted_owner_required",
            "queued": [], "blocked": []}, 200


def _due(value, now):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) <= now
    except (TypeError, ValueError):
        return False


# Fixed hosted CEO work. Existing legacy brief subscriptions and Gmail retain
# their own APIs, schedules and event families above.
_CEO_PAYLOAD_VERSION = "charlie_private_ceo_outbox_v1"
_CEO_MAILBOX_RESOURCE = "gmail_mailbox:charlnieuwendyk@gmail.com"
_CEO_SLOT_WINDOW = timedelta(minutes=15)
_CEO_READ_TYPES = frozenset(CEO_SCHEDULABLE_READ_RESOURCES)


def _ceo_aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("ceo_aware_clock_required")
    return value


def _ceo_cadence_slot(db_now, activation_not_before=None):
    """Only a current 15-minute SAST slot; no historical catch-up or default start."""
    try:
        observed, activated = _ceo_aware(db_now), _ceo_aware(activation_not_before)
    except (TypeError, ValueError):
        return None
    local = observed.astimezone(ZoneInfo("Africa/Johannesburg"))
    for hour, minute in ((17, 30), (7, 0)):
        slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot >= activated and timedelta(0) <= local - slot < _CEO_SLOT_WINDOW:
            weekly = hour == 7 and slot.weekday() == 0
            return {"event_type": "private_ceo_weekly_review" if weekly else "private_ceo_brief",
                    "cadence": "weekly" if weekly else "daily", "brief_slot": slot.isoformat()}
    return None


def _ceo_digest(value):
    import hashlib
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False, default=_ceo_json_default).encode("utf-8")).hexdigest()


def _ceo_connection(db):
    from modules.charlie.executive_store import _ceo_bounded_connection
    return _ceo_bounded_connection(db.get("database_url"), db.get("connect_factory"))


def _ceo_fence(cursor, store, lease, policy_contract):
    current = store._ceo_command_guard(cursor, lease)
    if (current.get("policy_id") != policy_contract.get("policy_id")
            or current.get("scope_sha256") != policy_contract.get("scope_sha256")
            or current.get("scope") != policy_contract.get("scope")
            or _ceo_aware(current.get("activated_at")) != _ceo_aware(policy_contract.get("activated_at"))):
        raise ValueError("ceo_work_policy_changed")
    return current


def _ceo_snapshot(store, lease, policy_contract, db):
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            contract = _ceo_fence(cursor, store, lease, policy_contract)
            cursor.execute("""
                select t.thread_id,b.telegram_chat_id,
                       coalesce(t.open_context_json->'scheduled_reads_v1','[]'::jsonb),
                       coalesce(t.open_context_json->'pending_follow_ups','[]'::jsonb),clock_timestamp(),
                       coalesce(t.open_context_json,'{}'::jsonb)
                from public.charlie_conversation_threads t
                join public.charlie_owner_bindings b on b.binding_id=t.binding_id
                where t.binding_id=%(binding)s and t.status='active' and b.status='active'
                order by t.thread_id limit 2
            """, {"binding": lease["binding_id"]})
            rows = cursor.fetchall()
            if len(rows) != 1 or len(rows[0]) != 6:
                raise ValueError("ceo_exact_owner_thread_required")
            thread_id, chat_id, scheduled, legacy, observed, context = rows[0]
            if (not isinstance(scheduled, list) or not isinstance(legacy, list) or len(scheduled) > 20
                    or not isinstance(context, dict) or not isinstance(context.get("commitments", []), list)
                    or len(context.get("commitments", [])) > 500):
                raise ValueError("ceo_work_context_shape_denied")
            goals = contract["scope"]["allowed_goal_ids"]
            cursor.execute("""
                select goal_id,title,status,priority,objective,business_area,success_metrics_json,constraints_json
                from public.charlie_executive_goals
                where goal_id=any(%(goals)s) and status='active'
                order by priority desc,goal_id limit 101
            """, {"goals": goals})
            active = cursor.fetchall()
            if any(row[0] not in goals for row in active) or len(active) > 100:
                raise ValueError("ceo_goal_scope_denied")
            return {"thread_id": thread_id, "chat_id": str(chat_id), "scheduled": scheduled,
                "legacy_count": len(legacy), "observed_at": _ceo_aware(observed),
                "commitments": [dict(item) for item in context.get("commitments", [])],
                "portfolio": context.get("ceo_portfolio_v1"), "goal_source_sha256": _ceo_digest(active),
                "goals": [{"goal_id": row[0], "title": str(row[1] or "")[:500], "priority": row[3],
                    "objective": row[4], "business_area": row[5], "success_metrics": row[6], "constraints": row[7]} for row in active]}


def _ceo_goal(explicit, snapshot, policy_contract):
    active = {row["goal_id"] for row in snapshot["goals"]}
    allowed = policy_contract["scope"]["allowed_goal_ids"]
    if explicit is not None:
        return explicit if isinstance(explicit, str) and explicit in allowed and explicit in active else None
    candidates = sorted(active.intersection(allowed))
    return candidates[0] if len(candidates) == 1 else None


def _ceo_read_resource(lease, capability, args=None):
    try:
        descriptor = build_schedulable_read("Read the approved exact source", {"type": capability, "args": args or {}, "risk_flags": []}, {}, binding_id=lease["binding_id"])
        return descriptor["resource_id"]
    except (ValueError, KeyError, TypeError):
        return None


def _ceo_read_plan(item, lease, policy_contract):
    spec = item.get("read_spec")
    if (item.get("binding_id") != lease["binding_id"] or not isinstance(spec, dict)
            or set(spec) != {"intent_type", "args", "subject"}
            or not isinstance(spec["args"], dict) or not isinstance(spec["subject"], dict)):
        raise ValueError("ceo_typed_read_binding_required")
    descriptor = build_schedulable_read(item.get("request") or "", {"type": spec["intent_type"], "args": spec["args"], "risk_flags": []},
        {"open_context": {"active_subject": spec["subject"]}}, binding_id=lease["binding_id"])
    capability, resource = descriptor["capability"], descriptor["resource_id"]
    scope = policy_contract["scope"]
    if (capability not in scope["allowed_capabilities"] or resource not in scope["allowed_resource_ids"]
            or descriptor["read_spec"] != spec
            or ("resource_id" in item and item["resource_id"] != resource)
            or ("read_subject_sha256" in item and item["read_subject_sha256"] != descriptor["subject_sha256"])):
        raise ValueError("ceo_read_scope_or_target_denied")
    return descriptor["plan"], capability, resource


def _ceo_reserve(cursor, store, lease, capability, resource, goal_id, subject_sha):
    key = store._ceo_private_read_key(lease, capability, resource, goal_id, subject_sha)
    reserved = store.authorize_and_record_ceo_private_read(cursor, lease, capability=capability,
        resource_id=resource, goal_id=goal_id, idempotency_key=key, subject_sha256=subject_sha)
    if reserved.get("allowed") is not True or reserved.get("model_cost") != "0" or reserved.get("model_calls_forbidden") is not True:
        raise ValueError("ceo_read_command_denied")
    return reserved


def _ceo_action_guard(guard, store, lease, command, capability, resource, subject_sha, db):
    if not guard():
        return False
    try:
        with _ceo_connection(db) as connection:
            with connection.cursor() as cursor:
                current = store.verify_ceo_private_read(cursor, lease, command,
                    expected_capability=capability, expected_resource_id=resource,
                    expected_subject_sha256=subject_sha)
                return current.get("allowed") is True
    except Exception:
        return False


def _ceo_read(store, lease, plan, command_id, capability, resource, subject_sha, guard, db, source_message_id=None, policy_contract=None):
    current = lambda: _ceo_action_guard(guard, store, lease, command_id, capability, resource, subject_sha, db)
    current.remaining_seconds = guard.remaining_seconds
    evidence = run_executive_plan(plan, command_id, runtime_context={"binding_id": lease["binding_id"],
        "source_message_id": source_message_id, "ceo_worker_lease": dict(lease), "model_calls_forbidden": True,
        "ceo_read_guard": current, "ceo_read_capability": capability, "ceo_read_resource": resource,
        "ceo_read_command_id": command_id, "ceo_read_subject_sha256": subject_sha, "ceo_read_db": db,
        "ceo_read_scope": (policy_contract or {}).get("scope")},
        guard=current, minimum_remaining_seconds=30)
    if any((item.get("result") or {}).get("reconciliation_required") is True for item in evidence):
        raise ValueError("ceo_read_transport_reconciliation_required")
    # Autonomous work is deliberately deterministic: no model/provider fallback.
    text = compose_executive_reply(plan, evidence, allow_model=False)
    return evidence, text


def _ceo_complete_read(cursor, lease, command_id, evidence):
    succeeded = bool(evidence) and all(item.get("success") is True for item in evidence)
    cursor.execute("""
        update public.charlie_control_commands set status=%(status)s,completed_at=clock_timestamp(),
            result_json=%(result)s::jsonb where command_id=%(command)s and status='authorized'
          and exists (select 1 from app_private.charlie_executive_worker_state s
              join public.charlie_delegation_policies p on p.policy_id=s.policy_id
              join public.charlie_owner_bindings b on b.binding_id=s.binding_id
              where s.binding_id=%(binding)s and s.lease_id=%(lease)s::uuid and s.generation=%(generation)s
                and s.owner_instance_id=%(instance)s and s.owner_process_nonce=%(nonce)s::uuid
                and s.enabled and p.enabled and b.status='active'
                and s.cycle_deadline_at>clock_timestamp() and s.lease_until>clock_timestamp()
                and (p.expires_at is null or p.expires_at>clock_timestamp()))
        returning command_id
    """, {"status": "succeeded" if succeeded else "failed", "command": command_id,
           "result": json.dumps({"result_sha256": _ceo_digest(evidence), "read_succeeded": succeeded}),
           "binding": lease["binding_id"], "lease": lease["lease_id"], "generation": lease["generation"],
           "instance": lease["instance_id"], "nonce": lease["process_nonce"]})
    if not cursor.fetchone():
        raise ValueError("ceo_read_completion_not_current")


def _ceo_payload(lease, snapshot, text, *, cadence, follow_up_id=None, slot=None):
    payload = {"version": _CEO_PAYLOAD_VERSION, "binding_id": lease["binding_id"],
        "thread_id": snapshot["thread_id"], "chat_id": snapshot["chat_id"],
        "private_text": str(text)[:3900], "cadence": cadence}
    if follow_up_id is not None:
        payload["follow_up_id"] = follow_up_id
    if slot is not None:
        payload["brief_slot"] = slot
    return payload


def _ceo_queue(cursor, store, lease, goal_id, event_type, logical_key, payload):
    subject_sha = store.private_ceo_subject_sha256(event_type, payload)
    resource = "telegram_private:" + payload["chat_id"]
    notify = _ceo_reserve(cursor, store, lease, "private_ceo_notify", resource, goal_id, subject_sha)
    if notify.get("created") is not True:
        raise ValueError("ceo_notification_command_already_attempted")
    payload = dict(payload, command_id=notify["command_id"])
    result = store.enqueue_private_ceo_outbox(cursor, lease, event_type=event_type,
        idempotency_key=logical_key, payload=payload, notification_command_id=notify["command_id"])
    if result.get("success") is not True:
        raise ValueError("ceo_notification_queue_denied")
    return dict(result, command_id=notify["command_id"])



def _ceo_thread(cursor, snapshot, lease):
    cursor.execute("""
        select b.telegram_chat_id,coalesce(t.open_context_json->'scheduled_reads_v1','[]'::jsonb)
        from public.charlie_conversation_threads t
        join public.charlie_owner_bindings b on b.binding_id=t.binding_id
        where t.thread_id=%(thread)s and t.binding_id=%(binding)s
          and t.status='active' and b.status='active' for update of t
    """, {"thread": snapshot["thread_id"], "binding": lease["binding_id"]})
    row = cursor.fetchone()
    if not row or str(row[0]) != snapshot["chat_id"] or not isinstance(row[1], list):
        raise ValueError("ceo_current_owner_thread_changed")
    return row[1]


def _ceo_save_scheduled(cursor, lease, thread_id, entries):
    cursor.execute("""
        update public.charlie_conversation_threads
        set open_context_json=jsonb_set(coalesce(open_context_json,'{}'::jsonb),
              '{scheduled_reads_v1}',%(entries)s::jsonb,true),updated_at=clock_timestamp()
        where thread_id=%(thread)s and binding_id=%(binding)s
          and exists (select 1 from app_private.charlie_executive_worker_state s
              join public.charlie_delegation_policies p on p.policy_id=s.policy_id
              join public.charlie_owner_bindings b on b.binding_id=s.binding_id
              where s.binding_id=%(binding)s and s.lease_id=%(lease)s::uuid and s.generation=%(generation)s
                and s.owner_instance_id=%(instance)s and s.owner_process_nonce=%(nonce)s::uuid
                and s.enabled and p.enabled and b.status='active'
                and s.cycle_deadline_at>clock_timestamp() and s.lease_until>clock_timestamp()
                and (p.expires_at is null or p.expires_at>clock_timestamp())) returning thread_id
    """, {"entries": json.dumps(entries), "thread": thread_id, "binding": lease["binding_id"],
           "lease": lease["lease_id"], "generation": lease["generation"],
           "instance": lease["instance_id"], "nonce": lease["process_nonce"]})
    if not cursor.fetchone():
        raise ValueError("ceo_scheduled_read_save_missing")


def _ceo_hold(store, lease, policy_contract, snapshot, item, reason, db):
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            _ceo_fence(cursor, store, lease, policy_contract)
            entries = _ceo_thread(cursor, snapshot, lease)
            matches = [entry for entry in entries if entry.get("follow_up_id") == item.get("follow_up_id")]
            if len(matches) != 1 or matches[0] != item:
                return False
            cursor.execute("select clock_timestamp()")
            matches[0].update({"status": "held", "hold_reason": reason,
                               "held_at": _ceo_aware(cursor.fetchone()[0]).isoformat()})
            _ceo_save_scheduled(cursor, lease, snapshot["thread_id"], entries)
    return True


def _ceo_claim_followup(store, lease, policy_contract, snapshot, item, capability, resource, goal_id, subject_sha, db):
    result = None
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            _ceo_fence(cursor, store, lease, policy_contract)
            entries = _ceo_thread(cursor, snapshot, lease)
            matches = [entry for entry in entries if entry.get("follow_up_id") == item.get("follow_up_id")]
            if len(matches) != 1 or matches[0] != item or item.get("status") != "pending":
                return None
            reserved = _ceo_reserve(cursor, store, lease, capability, resource, goal_id, subject_sha)
            if reserved.get("created") is not True:
                cursor.execute("select clock_timestamp()")
                matches[0].update({"status": "held", "hold_reason": "outcome_unknown",
                    "read_command_id": reserved["command_id"],
                    "held_at": _ceo_aware(cursor.fetchone()[0]).isoformat()})
                _ceo_save_scheduled(cursor, lease, snapshot["thread_id"], entries)
                return None
            cursor.execute("""
                select clock_timestamp(),lease_until,cycle_deadline_at
                from app_private.charlie_executive_worker_state
                where binding_id=%(binding)s and lease_id=%(lease)s::uuid and generation=%(generation)s
            """, {"binding": lease["binding_id"], "lease": lease["lease_id"], "generation": lease["generation"]})
            times = cursor.fetchone()
            if not times or not _due(item.get("due_at"), _ceo_aware(times[0])):
                raise ValueError("ceo_followup_not_due")
            matches[0].update({"status": "claimed", "read_command_id": reserved["command_id"],
                "claimed_lease": dict(lease), "claimed_at": _ceo_aware(times[0]).isoformat(),
                "claimed_lease_until": _ceo_aware(times[1]).isoformat(),
                "claimed_cycle_deadline_at": _ceo_aware(times[2]).isoformat()})
            _ceo_save_scheduled(cursor, lease, snapshot["thread_id"], entries)
            result = dict(matches[0])
    return result


def _ceo_finish_followup(store, lease, policy_contract, snapshot, claimed, goal_id,
                         capability, resource, subject_sha, evidence, text, db):
    result = None
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            _ceo_fence(cursor, store, lease, policy_contract)
            entries = _ceo_thread(cursor, snapshot, lease)
            matches = [entry for entry in entries if entry.get("follow_up_id") == claimed["follow_up_id"]]
            if len(matches) != 1 or matches[0] != claimed or claimed.get("claimed_lease") != lease:
                raise ValueError("ceo_followup_claim_changed")
            verified = store.verify_ceo_private_read(cursor, lease, claimed["read_command_id"],
                expected_capability=capability, expected_resource_id=resource,
                expected_subject_sha256=subject_sha)
            if verified.get("allowed") is not True:
                raise ValueError("ceo_followup_read_fence_lost")
            payload = _ceo_payload(lease, snapshot, "CHARLIE follow-up\n" + text,
                                   cadence="once", follow_up_id=claimed["follow_up_id"])
            logical_key = "ceo-followup:" + lease["binding_id"] + ":" + claimed["follow_up_id"]
            result = _ceo_queue(cursor, store, lease, goal_id, "private_ceo_follow_up", logical_key, payload)
            cursor.execute("select clock_timestamp()")
            matches[0].update({"status": "queued", "outbox_id": result["outbox_id"],
                "queued_at": _ceo_aware(cursor.fetchone()[0]).isoformat(),
                "command_id": result["command_id"]})
            _ceo_save_scheduled(cursor, lease, snapshot["thread_id"], entries)
            _ceo_complete_read(cursor, lease, claimed["read_command_id"], evidence)
    return result


def _ceo_feedback_projection(value):
    if isinstance(value, list) and value == []:
        return []
    from modules.charlie.admin_work import validated_email_owner_feedback
    return validated_email_owner_feedback(value)


def _ceo_owner_feedback_lines(evidence, *, nested_result=False):
    """Quote bounded owner assessments; they never grant action or closure."""
    projections, seen = [], set()
    for entry in evidence[:100]:
        if not isinstance(entry, dict) or entry.get("success") is not True:
            continue
        result = (entry.get("result") or {}) if nested_result else entry
        for projection in _ceo_feedback_projection(result.get("owner_feedback", [])):
            key = (projection["work_item_id"], projection["source_sha256"])
            if key not in seen:
                seen.add(key)
                projections.append(projection)
            if len(projections) == 100:
                from modules.charlie.admin_work import email_owner_feedback_lines
                return email_owner_feedback_lines(projections, limit=3)
    if not projections:
        return []
    from modules.charlie.admin_work import email_owner_feedback_lines
    return email_owner_feedback_lines(projections, limit=3)


def _ceo_cadence_portfolio_lines(lease, policy_contract, snapshot, *, reconciled_this_cycle=False):
    """Current charter projection; a retained review is never current verification."""
    previous = snapshot.get("portfolio")
    previous = previous if isinstance(previous, dict) else {}
    scope = policy_contract["scope"]
    goals = [goal for goal in snapshot["goals"] if goal["goal_id"] in scope["allowed_goal_ids"]]
    current_ids = {goal["goal_id"] for goal in goals}
    cached = previous.get("goals")
    same_source = (scope.get("binding_id") == lease["binding_id"]
        and previous.get("policy_id") == policy_contract.get("policy_id")
        and previous.get("scope_sha256") == policy_contract.get("scope_sha256")
        and previous.get("goal_source_sha256") == snapshot["goal_source_sha256"]
        and isinstance(cached, list) and all(isinstance(goal, dict) for goal in cached)
        and len(cached) == len(current_ids)
        and {goal.get("goal_id") for goal in cached} == current_ids)
    try:
        observed = _ceo_aware(previous.get("observed_at"))
        if observed > snapshot["observed_at"]:
            observed = None
    except (TypeError, ValueError):
        observed = None
    if (reconciled_this_cycle is True and same_source
            and observed is not None and observed == snapshot["observed_at"]):
        evidence = [entry for work in (previous.get("work") or [])
            if isinstance(work, dict) and work.get("goal_id") in current_ids
            and work.get("source_type") == "goal_domain_read"
            and work.get("observed_at") == observed.isoformat()
            for entry in (work.get("current_evidence") or [])]
        return (["Portfolio reviewed as of " + observed.isoformat() + "."]
            + _ceo_owner_feedback_lines(evidence) + render_ceo_portfolio(previous))
    if observed is not None:
        heading = "Retained portfolio review as of " + observed.isoformat() + "; current outcomes have not been rechecked."
        if not same_source:
            heading += " The retained review is not verified for the current goal scope."
    else:
        heading = "Portfolio timing is not verified; current outcomes need fresh reconciliation."
    # Use only the freshly loaded current goal titles. Old scope, evidence and
    # verified status remain retained in metadata, never copied into this brief.
    retained = {"goals": [{"goal_id": goal["goal_id"], "title": goal.get("title"),
        "status": "open", "waiting_reasons": ["current_outcome_unverified"],
        "current_evidence": []} for goal in goals], "scope_complete": False}
    return [heading] + render_ceo_portfolio(retained)


def _ceo_cadence(store, lease, policy_contract, snapshot, slot, goal_id, guard, db, source_limit, portfolio_current=False):
    scope = policy_contract["scope"]
    choices = [(capability, _ceo_read_resource(lease, capability))
        for capability in ("read_email_admin", "read_admin_work_items")
        if capability in scope["allowed_capabilities"]
        and _ceo_read_resource(lease, capability) in scope["allowed_resource_ids"]]
    if not choices or source_limit < 1:
        return None, 0, "scope_unavailable"
    logical_key = "ceo-cadence:" + lease["binding_id"] + ":" + slot["brief_slot"]
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            _ceo_fence(cursor, store, lease, policy_contract)
            _ceo_thread(cursor, snapshot, lease)
            cursor.execute("""
                select event_type,status,payload_json->>'binding_id',payload_json->>'thread_id',
                       payload_json->>'brief_slot' from public.charlie_notification_outbox
                where idempotency_key=%(key)s
            """, {"key": logical_key})
            previous = cursor.fetchone()
            if previous:
                if previous[0] != slot["event_type"] or previous[2:] != (lease["binding_id"], snapshot["thread_id"], slot["brief_slot"]):
                    raise ValueError("ceo_cadence_outbox_identity_changed")
                return None, 0, "already_recorded"
    evidence, reads = [], []
    for capability, resource in choices[:source_limit]:
        if not guard() or guard.remaining_seconds() < 30:
            break
        subject = {"kind": "cadence", "event_type": slot["event_type"], "brief_slot": slot["brief_slot"],
                   "read_type": capability, "binding_id": lease["binding_id"],
                   "goal_ids": sorted(row["goal_id"] for row in snapshot["goals"]), "goal_source_sha256": snapshot["goal_source_sha256"]}
        subject_sha = _ceo_digest(subject)
        with _ceo_connection(db) as connection:
            with connection.cursor() as cursor:
                _ceo_fence(cursor, store, lease, policy_contract)
                reserved = _ceo_reserve(cursor, store, lease, capability, resource, goal_id, subject_sha)
        if reserved.get("created") is not True:
            # A prior attempt is not permission to repeat source work or synthesize success.
            return None, len(reads), "outcome_unknown"
        plan = build_executive_plan("Read the approved executive source", {"type": capability, "args": {}, "risk_flags": []}, {}, exact_read=True)
        actual, _ = _ceo_read(store, lease, plan, reserved["command_id"], capability, resource, subject_sha, guard, db, policy_contract=policy_contract)
        reads.append((reserved["command_id"], capability, resource, subject_sha, actual))
        evidence.extend(actual)
    if not reads or not guard():
        return None, len(reads), "budget_held"
    heading = "CHARLIE weekly review and morning brief" if slot["cadence"] == "weekly" else ("CHARLIE morning brief" if "T07:00:" in slot["brief_slot"] else "CHARLIE afternoon brief")
    lines = [heading]
    lines.extend(_ceo_owner_feedback_lines(evidence, nested_result=True))
    lines.extend(_ceo_cadence_portfolio_lines(lease, policy_contract, snapshot, reconciled_this_cycle=portfolio_current))
    for entry in evidence:
        lines.append(str((entry.get("result") or {}).get("summary") or "An approved source could not be verified.")[:1600])
    if snapshot["legacy_count"]:
        lines.append(f"{snapshot['legacy_count']} older reminder(s) still need reconciliation; none was silently replayed.")
    if len(reads) < len(choices):
        lines.append("Some approved source coverage is still pending this cycle.")
    payload = _ceo_payload(lease, snapshot, "\n".join(lines), cadence=slot["cadence"], slot=slot["brief_slot"])
    result = None
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            _ceo_fence(cursor, store, lease, policy_contract)
            _ceo_thread(cursor, snapshot, lease)
            for command_id, capability, resource, subject_sha, actual in reads:
                verified = store.verify_ceo_private_read(cursor, lease, command_id,
                    expected_capability=capability, expected_resource_id=resource,
                    expected_subject_sha256=subject_sha)
                if verified.get("allowed") is not True:
                    raise ValueError("ceo_cadence_source_fence_lost")
            key = "ceo-cadence:" + lease["binding_id"] + ":" + slot["brief_slot"]
            result = _ceo_queue(cursor, store, lease, goal_id, slot["event_type"], key, payload)
            for command_id, capability, resource, subject_sha, actual in reads:
                _ceo_complete_read(cursor, lease, command_id, actual)
    return result, len(reads), "queued"


def run_ceo_work(lease, policy_contract, *, guard, sweep_due, db=None):
    """Fixed owner-scoped, zero-model work; no activation, global adoption or delivery."""
    counts = dict.fromkeys(("processed_count", "deferred_count", "failed_count", "blocked_count", "notification_queued_count"), 0)
    if (not isinstance(lease, dict) or not isinstance(lease.get("binding_id"), str)
            or not isinstance(policy_contract, dict) or not isinstance(policy_contract.get("scope"), dict)
            or policy_contract["scope"].get("binding_id") != lease["binding_id"]
            or not callable(guard) or not callable(getattr(guard, "remaining_seconds", None))
            or (db is not None and (not isinstance(db, dict) or not set(db) <= {"database_url", "connect_factory"}))):
        counts["blocked_count"] = 1
        return {"success": False, "counts": counts, "sweep_completed": False, "status": "ceo_work_binding_required"}
    try:
        _ceo_aware(policy_contract.get("activated_at"))
    except (TypeError, ValueError):
        counts["blocked_count"] = 1
        return {"success": False, "counts": counts, "sweep_completed": False, "status": "ceo_activation_clock_required"}
    if not guard():
        counts["blocked_count"] = 1
        return {"success": False, "counts": counts, "sweep_completed": False, "status": "ceo_work_guard_denied"}
    from modules.charlie import executive_store as store
    db = dict(db or {})
    sources = 0
    due_scope_checked = True
    try:
        snapshot = _ceo_snapshot(store, lease, policy_contract, db)
        portfolio_complete = not sweep_due
        portfolio_current = False
        if sweep_due:
            portfolio, delegated = _ceo_reconcile_portfolio(store, lease, policy_contract, snapshot, guard, db)
            if delegated.get("success") is not True:
                raise ValueError("ceo_delegated_work_not_reconciled")
            for key, value in (delegated.get("counts") or {}).items():
                if key not in counts or type(value) is not int or value < 0:
                    raise ValueError("ceo_delegated_counts_invalid")
                counts[key] += value
            portfolio_complete = portfolio is not None and portfolio["scope_complete"] is True
            portfolio_current = portfolio is not None
            sources += delegated.get("private_read_count", 0)
        slot = _ceo_cadence_slot(snapshot["observed_at"], policy_contract["activated_at"])
        if slot and sources < 2 and guard() and guard.remaining_seconds() >= 30:
            candidates = [goal for goal in snapshot["goals"] if goal["goal_id"] in policy_contract["scope"]["allowed_goal_ids"]]
            goal_id = sorted(candidates, key=lambda goal: (-int(goal.get("priority") or 0), goal["goal_id"]))[0]["goal_id"] if candidates else None
            if goal_id is None:
                counts["blocked_count"] += 1
            else:
                result, used, disposition = _ceo_cadence(store, lease, policy_contract, snapshot, slot, goal_id, guard, db, 2-sources, portfolio_current)
                sources += used
                if disposition == "queued":
                    counts["processed_count"] += 1
                    counts["notification_queued_count"] += int(result.get("created") is True)
                elif disposition == "outcome_unknown":
                    counts["failed_count"] += 1
                    return {"success": False, "counts": counts, "sweep_completed": False,
                        "status": "ceo_cadence_outcome_unknown_no_replay", "reconciliation_required": True,
                        "retry_permitted": False, "model_calls": 0, "business_completion_claim": False}
                elif disposition == "scope_unavailable":
                    counts["blocked_count"] += 1
                elif disposition == "budget_held":
                    counts["deferred_count"] += 1
        for item in sorted(snapshot["scheduled"], key=lambda value: str(value.get("due_at") or "") if isinstance(value, dict) else ""):
            if not isinstance(item, dict):
                counts["blocked_count"] += 1
                continue
            if item.get("status") == "claimed":
                try:
                    if item.get("claimed_lease") != lease and _ceo_aware(item.get("claimed_lease_until")) <= snapshot["observed_at"]:
                        if _ceo_hold(store, lease, policy_contract, snapshot, item, "outcome_unknown", db):
                            counts["blocked_count"] += 1
                except (TypeError, ValueError):
                    counts["blocked_count"] += 1
                continue
            if item.get("status") != "pending" or not _due(item.get("due_at"), snapshot["observed_at"]):
                continue
            if sources >= 2 or not guard() or guard.remaining_seconds() < 30:
                counts["deferred_count"] += 1
                due_scope_checked = False
                continue
            goal_id = _ceo_goal(item.get("goal_id"), snapshot, policy_contract)
            try:
                if not goal_id or not item.get("follow_up_id") or not item.get("source_message_id"):
                    raise ValueError("ceo_explicit_goal_or_source_required")
                plan, capability, resource = _ceo_read_plan(item, lease, policy_contract)
            except ValueError:
                if _ceo_hold(store, lease, policy_contract, snapshot, item, "scope_or_target_unavailable", db):
                    counts["blocked_count"] += 1
                continue
            subject_sha = _ceo_digest({"follow_up_id": item["follow_up_id"], "source_message_id": item["source_message_id"],
                "read_spec": item["read_spec"], "due_at": item["due_at"], "goal_id": goal_id})
            claimed = _ceo_claim_followup(store, lease, policy_contract, snapshot, item, capability, resource, goal_id, subject_sha, db)
            if claimed is None:
                counts["deferred_count"] += 1
                return {"success": False, "counts": counts, "sweep_completed": False,
                    "status": "ceo_followup_claim_reconciliation_required", "reconciliation_required": True,
                    "retry_permitted": False, "model_calls": 0, "business_completion_claim": False}
            evidence, text = _ceo_read(store, lease, plan, claimed["read_command_id"], capability,
                resource, subject_sha, guard, db, item["source_message_id"], policy_contract)
            sources += 1
            if not guard():
                counts["deferred_count"] += 1
                break
            result = _ceo_finish_followup(store, lease, policy_contract, snapshot, claimed, goal_id,
                capability, resource, subject_sha, evidence, text, db)
            counts["processed_count"] += 1
            counts["notification_queued_count"] += int(result.get("created") is True)
            counts["failed_count"] += int(not evidence or not all(entry.get("success") is True for entry in evidence))
        success = counts["failed_count"] == 0 and counts["blocked_count"] == 0
        return {"success": success, "counts": counts,
                "sweep_completed": bool(sweep_due) and success and portfolio_complete and due_scope_checked,
                "status": "ceo_work_reconciled", "model_calls": 0, "business_completion_claim": False}
    except Exception:
        counts["failed_count"] += 1
        return {"success": False, "counts": counts, "sweep_completed": False,
                "status": "ceo_work_unknown_no_replay", "reconciliation_required": True,
                "retry_permitted": False, "model_calls": 0, "business_completion_claim": False}



def _ceo_save_portfolio(store, lease, policy_contract, snapshot, portfolio, db):
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            _ceo_fence(cursor, store, lease, policy_contract)
            _ceo_thread(cursor, snapshot, lease)
            cursor.execute("select open_context_json from public.charlie_conversation_threads where thread_id=%(thread)s and binding_id=%(binding)s for update", {"thread": snapshot["thread_id"], "binding": lease["binding_id"]})
            row = cursor.fetchone()
            if not row or not isinstance(row[0], dict) or row[0].get("commitments", []) != snapshot["commitments"]:
                raise ValueError("ceo_commitment_source_changed")
            cursor.execute("""select goal_id,title,status,priority,objective,business_area,success_metrics_json,constraints_json
                from public.charlie_executive_goals where goal_id=any(%(goals)s) and status='active'
                order by priority desc,goal_id limit 101 for share""", {"goals": policy_contract["scope"]["allowed_goal_ids"]})
            if _ceo_digest(cursor.fetchall()) != snapshot["goal_source_sha256"]:
                raise ValueError("ceo_goal_charter_source_changed")
            current = dict(row[0])
            current["ceo_portfolio_v1"] = {key: value for key, value in portfolio.items() if key != "commitments"}
            current["commitments"] = portfolio["commitments"]
            cursor.execute("""update public.charlie_conversation_threads set open_context_json=%(context)s::jsonb,updated_at=clock_timestamp()
                where thread_id=%(thread)s and binding_id=%(binding)s
                and exists (select 1 from app_private.charlie_executive_worker_state s
                    join public.charlie_delegation_policies p on p.policy_id=s.policy_id
                    join public.charlie_owner_bindings b on b.binding_id=s.binding_id
                    where s.binding_id=%(binding)s and s.lease_id=%(lease)s::uuid and s.generation=%(generation)s
                    and s.owner_instance_id=%(instance)s and s.owner_process_nonce=%(nonce)s::uuid
                    and s.enabled and p.enabled and b.status='active'
                    and s.cycle_deadline_at>clock_timestamp() and s.lease_until>clock_timestamp()
                    and (p.expires_at is null or p.expires_at>clock_timestamp())) returning thread_id""",
                {"context": json.dumps(current, allow_nan=False, default=_ceo_json_default), "thread": snapshot["thread_id"], "binding": lease["binding_id"],
                 "lease": lease["lease_id"], "generation": lease["generation"], "instance": lease["instance_id"], "nonce": lease["process_nonce"]})
            if not cursor.fetchone():
                raise ValueError("ceo_portfolio_fence_lost")


def _ceo_reconcile_portfolio(store, lease, policy_contract, snapshot, guard, db):
    from modules.charlie.executive_runtime import reconcile_ceo_delegated_work
    if not guard() or guard.remaining_seconds() < 30:
        return None, {"success": True, "counts": {"deferred_count": 1}, "scope_complete": False, "continuation": "cycle_window_held"}
    hints = [{key: item[key] for key in ("type", "goal_id", "work_item_id", "mission_id", "source_message_id", "source_version", "status", "next_check") if key in item}
        for item in snapshot["commitments"] if isinstance(item, dict)]
    previous = snapshot.get("portfolio") if isinstance(snapshot.get("portfolio"), dict) else {}
    same_source = (previous.get("policy_id") == policy_contract.get("policy_id")
        and previous.get("scope_sha256") == policy_contract.get("scope_sha256")
        and previous.get("goal_source_sha256") == snapshot["goal_source_sha256"]
        and previous.get("scope_complete") is False)
    continuation = previous.get("delegation_continuation") if same_source else None
    delegated = reconcile_ceo_delegated_work(lease, policy_contract, guard=guard,
        database_url=db.get("database_url"), connect_factory=db.get("connect_factory"), candidates=hints,
        continuation=continuation)
    if (not isinstance(delegated, dict) or delegated.get("reconciliation_required") is True
            or type(delegated.get("scope_complete")) is not bool or not isinstance(delegated.get("work"), list)):
        raise ValueError("ceo_delegated_reconciliation_unknown")
    if any(not isinstance(item, dict) or item.get("reconciliation_required") is True for item in delegated["work"]):
        raise ValueError("ceo_delegated_outcome_unknown")
    if not guard():
        raise ValueError("ceo_portfolio_guard_lost")
    invalidated = delegated.get("source_changed") is True or delegated.get("continuation_invalidated") is True
    old = previous.get("work") or [] if same_source and not invalidated else []
    if not isinstance(old, list):
        raise ValueError("ceo_previous_work_shape_changed")
    def identity(item):
        return (item.get("goal_id"), "awi", item["work_item_id"]) if item.get("work_item_id") else ((item.get("goal_id"), "mission", item["mission_id"]) if item.get("mission_id") else (item.get("goal_id"), item.get("source_type")))
    work = list(delegated["work"])
    current_ids = {identity(item) for item in work}
    work = [dict(item) for item in old if isinstance(item, dict) and identity(item) not in current_ids] + work
    ordered_goals = sorted(snapshot["goals"], key=lambda value: (-int(value.get("priority") or 0), value["goal_id"]))
    goal_after = previous.get("goal_after_id") if same_source and not invalidated else None
    ids = [goal["goal_id"] for goal in ordered_goals]
    if goal_after is not None and goal_after not in ids:
        raise ValueError("ceo_goal_cursor_source_changed")
    start = ids.index(goal_after) + 1 if goal_after is not None else 0
    used = 0
    # Current cadence owns its slot; ordinary goal evidence continues next tick.
    source_limit = 0 if _ceo_cadence_slot(snapshot["observed_at"], policy_contract["activated_at"]) else 2
    for goal in ordered_goals[start:]:
        capability = _CEO_GOAL_READS.get(str(goal.get("business_area") or "").lower())
        qualified = (capability in policy_contract["scope"].get("allowed_capabilities", [])
            and _ceo_read_resource(lease, capability) in policy_contract["scope"].get("allowed_resource_ids", []))
        if qualified and used >= source_limit:
            break
        observation, count = _ceo_goal_observation(store, lease, policy_contract, snapshot, goal, guard, db)
        if observation is None:
            break
        work = [row for row in work if not (row.get("source_type") == "goal_domain_read" and row.get("goal_id") == goal["goal_id"])] + [observation]
        used += count
        goal_after = goal["goal_id"]
    goals_complete = not ids or goal_after == ids[-1]
    coverage_held = [row for row in work if row.get("source_type") == "goal_domain_read" and row.get("status") in {"held", "source_unavailable"}]
    if goals_complete and coverage_held:
        goal_after = None  # Natural next-cycle read pass; old observations remain retained.
    scope_complete = delegated["scope_complete"] and goals_complete and not invalidated and not coverage_held
    portfolio = reconcile_ceo_portfolio(snapshot["goals"], snapshot["commitments"], work,
        observed_at=snapshot["observed_at"].isoformat(), scope_complete=scope_complete,
        continuation={"delegation": delegated.get("continuation"), "goal_after_id": goal_after} if not scope_complete else None)
    portfolio.update({"work": work, "delegation_continuation": delegated.get("continuation"), "goal_after_id": goal_after,
        "policy_id": policy_contract.get("policy_id"), "scope_sha256": policy_contract.get("scope_sha256"),
        "goal_source_sha256": snapshot["goal_source_sha256"]})
    delegated = dict(delegated)
    delegated["counts"] = dict(delegated.get("counts") or {})
    delegated["private_read_count"] = used
    if coverage_held:
        delegated["counts"]["blocked_count"] = delegated["counts"].get("blocked_count", 0) + len(coverage_held)
    if not scope_complete:
        delegated["counts"]["deferred_count"] = delegated["counts"].get("deferred_count", 0) + 1
    _ceo_save_portfolio(store, lease, policy_contract, snapshot, portfolio, db)
    snapshot["portfolio"] = portfolio
    return portfolio, delegated



_CEO_GOAL_READS = {"engineering": "read_core_status", "core": "read_core_status", "governance": "read_decisions",
    "orders": "read_orders_status", "farm": "read_farm_status", "sales": "read_sam_status", "sam": "read_sam_status",
    "marketing": "read_beacon_status", "beacon": "read_beacon_status", "improvement": "read_analyst",
    "workforce": "read_workforce", "business": "read_business_status", "private_email": "read_email_admin",
    "email": "read_email_admin", "administration": "read_admin_work_items", "admin": "read_admin_work_items", "executive": "read_admin_work_items",
    "owner": "read_admin_work_items", "operations": "read_business_status"}


def _ceo_goal_observation(store, lease, policy_contract, snapshot, goal, guard, db):
    capability = _CEO_GOAL_READS.get(str(goal.get("business_area") or "").lower())
    resource = _ceo_read_resource(lease, capability) if capability else None
    scope = policy_contract["scope"]
    base = {"goal_id": goal["goal_id"], "source_type": "goal_domain_read", "resource_id": resource,
        "verified_outcome": False, "observed_at": snapshot["observed_at"].isoformat()}
    if not capability or capability not in scope["allowed_capabilities"] or resource not in scope["allowed_resource_ids"]:
        return {**base, "status": "held", "waiting_reason": "domain_read_scope_unavailable:" + str(capability or goal.get("business_area") or "unspecified")}, 0
    if not guard() or guard.remaining_seconds() < 30:
        return None, 0
    plan = build_schedulable_read("Assess current evidence for the approved goal", {"type": capability, "args": {}, "risk_flags": []}, {}, binding_id=lease["binding_id"])["plan"]
    subject_sha = _ceo_digest({"goal_id": goal["goal_id"], "goal_source_sha256": snapshot["goal_source_sha256"],
        "capability": capability, "resource_id": resource, "observed_at": snapshot["observed_at"].isoformat()})
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            _ceo_fence(cursor, store, lease, policy_contract)
            reserved = _ceo_reserve(cursor, store, lease, capability, resource, goal["goal_id"], subject_sha)
    if reserved.get("created") is not True:
        raise ValueError("ceo_goal_read_prior_attempt_requires_reconciliation")
    evidence, text = _ceo_read(store, lease, plan, reserved["command_id"], capability, resource, subject_sha, guard, db, policy_contract=policy_contract)
    if not guard():
        raise ValueError("ceo_goal_read_guard_lost")
    owner_feedback = [_ceo_feedback_projection((item.get("result") or {}).get("owner_feedback", []))
        if item.get("success") is True else [] for item in evidence]
    with _ceo_connection(db) as connection:
        with connection.cursor() as cursor:
            _ceo_fence(cursor, store, lease, policy_contract)
            verified = store.verify_ceo_private_read(cursor, lease, reserved["command_id"], expected_capability=capability,
                expected_resource_id=resource, expected_subject_sha256=subject_sha)
            if verified.get("allowed") is not True:
                raise ValueError("ceo_goal_read_not_current")
            _ceo_complete_read(cursor, lease, reserved["command_id"], evidence)
    succeeded = bool(evidence) and all(item.get("success") is True for item in evidence)
    return {**base, "command_id": reserved["command_id"], "status": "observed" if succeeded else "source_unavailable",
        "waiting_reason": "success_metrics_require_canonical_outcome_evidence" if succeeded else "authoritative_source_unavailable",
        "current_evidence": [{"capability": item.get("intent_type"), "source_of_truth": item.get("source_of_truth"),
            "observed_at": item.get("observed_at"), "freshness_seconds": item.get("freshness_seconds"),
            "result_sha256": _ceo_digest(item.get("result") or {}), "success": item.get("success"), "status": item.get("status"),
            "summary": str((item.get("result") or {}).get("summary") or "")[:1200],
            "owner_feedback": feedback} for item, feedback in zip(evidence, owner_feedback)]}, 1



def _ceo_json_default(value):
    """Canonical existing read values only; never stringify arbitrary objects."""
    from datetime import date
    from decimal import Decimal
    from uuid import UUID
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    raise TypeError("ceo_read_evidence_not_json_serializable")
