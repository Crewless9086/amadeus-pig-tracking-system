"""Supabase persistence for the CHARLIE executive control plane."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from modules.charlie.mission_store import _connect, _database_url


def upsert_executive_goal(goal, database_url=None, connect_factory=None):
    """Record an explicit owner goal without deriving business intent from a model."""
    goal = goal if isinstance(goal, dict) else {}
    required = ("goal_id", "title", "objective", "business_area")
    missing = [field for field in required if not str(goal.get(field) or "").strip()]
    metrics = goal.get("success_metrics")
    constraints = goal.get("constraints")
    if missing or not isinstance(metrics, list) or not metrics:
        return {"success": False, "status": "executive_goal_fields_required", "missing_fields": missing}, 400
    if constraints is not None and not isinstance(constraints, list):
        return {"success": False, "status": "executive_goal_constraints_invalid"}, 400
    priority = max(0, min(int(goal.get("priority") or 50), 100))
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_executive_goals (
                        goal_id,title,objective,business_area,priority,status,
                        success_metrics_json,constraints_json,created_by
                    ) values (
                        %(id)s,%(title)s,%(objective)s,%(area)s,%(priority)s,'active',
                        %(metrics)s::jsonb,%(constraints)s::jsonb,'charl'
                    ) on conflict (goal_id) do update set
                        title=excluded.title,objective=excluded.objective,
                        business_area=excluded.business_area,priority=excluded.priority,
                        status='active',success_metrics_json=excluded.success_metrics_json,
                        constraints_json=excluded.constraints_json,updated_at=now()
                    returning goal_id
                """, {
                    "id": str(goal["goal_id"]), "title": str(goal["title"]),
                    "objective": str(goal["objective"]), "area": str(goal["business_area"]),
                    "priority": priority, "metrics": json.dumps(metrics),
                    "constraints": json.dumps(constraints or []),
                })
                row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "executive_goal_write_failed", "error_type": exc.__class__.__name__}, 503
    try:
        _wake_ceo_goal_owners(goal["goal_id"],database_url=database_url,connect_factory=connect_factory)
    except Exception:
        pass  # The committed owner goal survives; the fallback sweep recovers.
    return {"success": bool(row), "status": "executive_goal_recorded", "goal_id": row[0] if row else str(goal["goal_id"])}, 200


def append_executive_goal_engineering_constraint(goal_id=None, entry=None, *,
        expected_updated_at=None, expected_version=None, actor_id=None, source_ref=None,
        request_id=None, database_url=None):
    """Append one typed rule under a locked full-row preimage; never grant execution.

    Version: SHA256 of canonical _goal_row JSON, UTF-8/sorted keys/comma-colon,
    ensure_ascii=False/allow_nan=False, with created_at/updated_at UTC ISO strings.
    Expected time and version are mandatory. Caller attribution is not authentication.
    The API owns its normal connection context, with no borrowed connection/factory.
    """
    import re
    def version(row):
        value = _goal_row(row)
        for key in ("created_at", "updated_at"):
            value[key] = _ceo_time(value[key]).astimezone(timezone.utc).isoformat()
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    if (not _ceo_identifier(goal_id) or not _ceo_identifier(actor_id)
            or not isinstance(source_ref, str) or not 1 <= len(source_ref) <= 512
            or source_ref != source_ref.strip() or any(ord(c) < 32 or ord(c) == 127 for c in source_ref)
            or not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id)
            or not isinstance(expected_version, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_version)):
        return {"success": False, "status": "executive_goal_constraint_fields_required", "retry_permitted": False}, 400
    try:
        expected_time = _ceo_time(expected_updated_at)
        if not isinstance(entry, dict) or set(entry) != {"ceo_engineering"}:
            raise ValueError("entry")
        entry = json.loads(json.dumps(entry, sort_keys=True, ensure_ascii=False, allow_nan=False))
        rule = _ceo_core_goal_rule([entry])
    except (TypeError, ValueError, OverflowError):
        return {"success": False, "status": "executive_goal_engineering_constraint_invalid", "retry_permitted": False}, 400
    write_attempted = False
    try:
        from modules.charlie.operational_events import build_event
        from modules.charlie.mission_store import _insert_operational_event
        with _ceo_bounded_connection(_database_url(database_url), read_only=False, repeatable_read=False) as connection:
            if connection.autocommit is not False:
                raise ValueError("goal_constraint_transaction_required")
            with connection.cursor() as cursor:
                cursor.execute("""select goal_id,title,objective,business_area,priority,status,
                    success_metrics_json,constraints_json,created_by,created_at,updated_at
                    from public.charlie_executive_goals where goal_id=%(goal_id)s for update""", {"goal_id": goal_id})
                before = cursor.fetchone()
                if not before:
                    return {"success": False, "status": "executive_goal_not_found", "retry_permitted": False}, 404
                if len(before) != 11 or before[0] != goal_id or not isinstance(before[6], list) or not isinstance(before[7], list):
                    return {"success": False, "status": "executive_goal_constraint_preimage_invalid", "retry_permitted": False}, 409
                if before[5] != "active":
                    return {"success": False, "status": "executive_goal_not_active", "retry_permitted": False}, 409
                before_version = version(before)
                if _ceo_time(before[10]) != expected_time or before_version != expected_version:
                    return {"success": False, "status": "executive_goal_constraint_version_changed", "retry_permitted": False}, 409
                if any(isinstance(value, dict) and "ceo_engineering" in value for value in before[7]):
                    return {"success": False, "status": "executive_goal_engineering_constraint_present", "retry_permitted": False}, 409
                try:
                    _ceo_core_arguments({"repository": _CEO_CORE_REPOSITORY,
                        "title": rule.get("title", str(before[1] or "").strip()[:160]),
                        "instructions": rule.get("instructions", before[2]),
                        "requested_paths": rule.get("allowed_paths"),
                        "acceptance_criteria": rule.get("acceptance_criteria"),
                        "model_cost_limit": rule.get("model_cost_limit")})
                    if "source_message_id" in rule and (not isinstance(rule["source_message_id"], str)
                            or not re.fullmatch(r"MSG-[0-9A-F]{20}", rule["source_message_id"])):
                        raise ValueError("source")
                except (TypeError, ValueError, OverflowError):
                    return {"success": False, "status": "executive_goal_engineering_constraint_invalid", "retry_permitted": False}, 400
                appended = before[7] + [entry]
                write_attempted = True
                cursor.execute("""update public.charlie_executive_goals
                    set constraints_json=%(constraints)s::jsonb,updated_at=clock_timestamp()
                    where goal_id=%(goal_id)s and status='active' and updated_at=%(expected_updated_at)s
                    returning goal_id,title,objective,business_area,priority,status,
                        success_metrics_json,constraints_json,created_by,created_at,updated_at""",
                    {"goal_id": goal_id, "constraints": json.dumps(appended, ensure_ascii=False, allow_nan=False),
                     "expected_updated_at": expected_time})
                after = cursor.fetchone()
                if (not after or len(after) != 11 or after[:7] != before[:7]
                        or after[8:10] != before[8:10] or after[7] != appended):
                    raise ValueError("goal_constraint_update_unverified")
                after_version = version(after)
                rule_hash = hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()
                observed = _ceo_time(after[10]).astimezone(timezone.utc).isoformat()
                ready = build_event({"event_type": "charlie_executive_goal_engineering_constraint_appended",
                    "domain": "missions", "aggregate_type": "charlie_executive_goal", "aggregate_id": goal_id,
                    "source_system": "charlie_executive_goal_api", "source_record_id": request_id,
                    "authority_tier": "observe", "privacy_class": "owner_private", "actor_type": "system",
                    "actor_id": actor_id, "correlation_id": request_id,
                    "idempotency_key": "charlie-goal-engineering:" + goal_id + ":" + request_id,
                    "occurred_at": observed,
                    "payload": {"actor_id": actor_id, "source_ref": source_ref, "request_id": request_id,
                        "before_version": before_version, "after_version": after_version, "rule_sha256": rule_hash},
                    "provenance": {"source_ref": source_ref}}, recorded_at=observed)
                if ready.get("accepted") is not True or not _insert_operational_event(cursor, ready["event"]):
                    raise ValueError("goal_constraint_audit_unverified")
                event_id = ready["event"]["event_id"]
        if connection.closed is not True or cursor.closed is not True:
            raise ValueError("goal_constraint_cleanup_unverified")
        return {"success": True, "status": "executive_goal_engineering_constraint_appended", "goal_id": goal_id,
            "before_version": before_version, "version": after_version, "updated_at": observed,
            "rule_sha256": rule_hash, "event_id": event_id, "retry_permitted": False,
            "authority_or_dispatch_created": False}, 200
    except Exception as exc:
        return {"success": False, "status": "executive_goal_constraint_write_uncertain" if write_attempted
            else "executive_goal_constraint_unavailable", "error_type": type(exc).__name__,
            "reconciliation_required": write_attempted, "retry_permitted": False}, 503


def load_executive_context(database_url=None, connect_factory=None):
    database_url = _database_url(database_url)
    if not database_url and connect_factory is None:
        return {"success": False, "status": "not_configured", "policies": [], "goals": []}, 503
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    select policy_id, capability, scope_json, authority_tier, enabled,
                           expires_at, max_actions, max_cost, rollback_required,
                           deterministic_gate_required, metadata_json
                    from public.charlie_delegation_policies
                    where enabled = true and (expires_at is null or expires_at > now())
                """)
                policies = [_policy_row(row) for row in cursor.fetchall()]
                cursor.execute("""
                    select goal_id, title, objective, business_area, priority, status,
                           success_metrics_json, constraints_json, created_by, created_at, updated_at
                    from public.charlie_executive_goals where status = 'active'
                    order by priority desc, created_at
                """)
                goals = [_goal_row(row) for row in cursor.fetchall()]
                cursor.execute("""
                    select capability_key,runs,clean_passes,recoveries,escaped_defects,
                           human_edits,rollbacks,tier,last_result,evidence_version,last_evaluated_at
                    from public.charlie_capability_trust
                """)
                trust = [{
                    "capability_key": row[0], "runs": row[1], "clean_passes": row[2], "recoveries": row[3],
                    "escaped_defects": row[4], "human_edits": row[5], "rollbacks": row[6], "tier": row[7],
                    "last_result": row[8], "evidence_version": row[9], "last_evaluated_at": row[10].isoformat() if row[10] else None,
                } for row in cursor.fetchall()]
    except Exception as exc:
        return {"success": False, "status": "executive_context_read_failed", "error_type": exc.__class__.__name__, "policies": [], "goals": []}, 503
    return {"success": True, "status": "ok", "policies": policies, "goals": goals, "trust": trust}, 200


def record_control_command(command, database_url=None, connect_factory=None):
    command = command if isinstance(command, dict) else {}
    key = str(command.get("idempotency_key") or "").strip()
    if not key:
        return {"success": False, "status": "idempotency_key_required"}, 400
    command_id = "CMD-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20].upper()
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_control_commands (
                        command_id, idempotency_key, mission_id, goal_id, command_type,
                        authority_tier, policy_id, status, payload_json
                    ) select %(command_id)s, %(key)s, %(mission_id)s, %(goal_id)s,
                             %(command_type)s, %(authority_tier)s, p.policy_id,
                             %(status)s, %(payload)s::jsonb
                      from public.charlie_delegation_policies p
                     where p.policy_id = %(policy_id)s and p.enabled = true
                       and (p.expires_at is null or p.expires_at > now())
                       and (p.max_actions = 0 or (
                           select count(*) from public.charlie_control_commands c
                           where c.policy_id = p.policy_id
                       ) < p.max_actions)
                    on conflict (idempotency_key) do nothing
                    returning command_id
                """, {
                    "command_id": command_id, "key": key, "mission_id": command.get("mission_id") or None,
                    "goal_id": command.get("goal_id") or None, "command_type": command.get("action") or "unknown",
                    "authority_tier": command.get("authority_tier") or "auto", "policy_id": command.get("policy_id") or "",
                    "status": "authorized", "payload": json.dumps(command),
                })
                created = bool(cursor.fetchall())
                existing = False
                existing_status = ""
                if not created:
                    cursor.execute(
                        "select status from public.charlie_control_commands where idempotency_key = %(key)s",
                        {"key": key},
                    )
                    row = cursor.fetchone()
                    existing = bool(row)
                    existing_status = str(row[0] or "") if row else ""
    except Exception as exc:
        return {"success": False, "status": "control_command_write_failed", "error_type": exc.__class__.__name__}, 503
    if not created and not existing:
        return {"success": False, "status": "control_command_not_authorized", "command_id": command_id, "created": False, "existing": False}, 403
    return {
        "success": True, "status": "created" if created else "duplicate",
        "command_id": command_id, "created": created, "existing": existing,
        "existing_status": existing_status,
    }, 201 if created else 200


def complete_control_command(command_id, *, success, result=None, error="", database_url=None, connect_factory=None):
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    update public.charlie_control_commands
                    set status = %(status)s, result_json = %(result)s::jsonb,
                        error_text = %(error)s, attempt_count = attempt_count + 1,
                        started_at = coalesce(started_at, now()), completed_at = now()
                    where command_id = %(command_id)s returning command_id
                """, {"status": "succeeded" if success else "failed", "result": json.dumps(result or {}), "error": str(error or "")[:2000], "command_id": command_id})
                found = bool(cursor.fetchall())
    except Exception as exc:
        return {"success": False, "status": "control_command_complete_failed", "error_type": exc.__class__.__name__}, 503
    return {"success": found, "status": "ok" if found else "not_found"}, 200 if found else 404


def upsert_recovery_case(mission_id, decision, database_url=None, connect_factory=None):
    failure_class = str(decision.get("failure_class") or decision.get("block_class") or "system_repair_required").strip()
    candidate_revision = str(decision.get("candidate_revision") or "").strip()
    fingerprint = hashlib.sha256(
        f"{mission_id}:{candidate_revision}:{failure_class}".encode("utf-8")
    ).hexdigest()[:24]
    recovery_id = "REC-" + hashlib.sha256(f"{mission_id}:{fingerprint}".encode("utf-8")).hexdigest()[:20].upper()
    now = datetime.now(timezone.utc)
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_recovery_cases (
                        recovery_id, mission_id, fingerprint, block_class, responsible_stage,
                        status, attempt_limit, next_attempt_at, deadline_at, evidence_json
                    ) values (%(id)s, %(mission)s, %(fingerprint)s, %(block_class)s, %(stage)s,
                              'scheduled', 3, %(next)s, %(deadline)s, %(evidence)s::jsonb)
                    on conflict (mission_id, fingerprint) do update set
                        responsible_stage = excluded.responsible_stage,
                        status = case
                            when charlie_recovery_cases.status in ('resolved','cancelled','halted') then charlie_recovery_cases.status
                            when charlie_recovery_cases.attempt_count + 1 >= charlie_recovery_cases.attempt_limit then 'halted'
                            else 'running'
                        end,
                        attempt_count = case when charlie_recovery_cases.status in ('resolved','cancelled') then charlie_recovery_cases.attempt_count else charlie_recovery_cases.attempt_count + 1 end,
                        next_attempt_at = case when charlie_recovery_cases.status in ('resolved','cancelled') then charlie_recovery_cases.next_attempt_at else excluded.next_attempt_at end,
                        evidence_json = excluded.evidence_json,
                        updated_at = now()
                    returning recovery_id, status, attempt_count, attempt_limit
                """, {
                    "id": recovery_id, "mission": mission_id, "fingerprint": fingerprint,
                    "block_class": decision.get("block_class") or "system_repair_required",
                    "stage": decision.get("target_stage") or "planner", "next": now,
                    "deadline": now + timedelta(hours=8), "evidence": json.dumps(decision),
                })
                row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "recovery_case_write_failed", "error_type": exc.__class__.__name__}, 503
    halted = row[1] == "halted" or int(row[2] or 0) >= int(row[3] or 3)
    return {"success": not halted, "status": "recovery_limit_halted" if halted else "ok", "recovery_id": row[0], "recovery_status": row[1], "attempt_count": row[2], "attempt_limit": row[3]}, 409 if halted else 200


def queue_outbox(event_type, payload, *, idempotency_key, channel="telegram", database_url=None, connect_factory=None):
    # The canonical CEO insertion transaction owns this reserved family/lane.
    if str(event_type or "").startswith("private_ceo_"):
        return {"success": False, "status": "private_ceo_parent_insertion_required"}, 403
    outbox_id = "OUT-" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:20].upper()
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_notification_outbox
                        (outbox_id, idempotency_key, channel, event_type, payload_json)
                    values (%(id)s, %(key)s, %(channel)s, %(event)s, %(payload)s::jsonb)
                    on conflict (idempotency_key) do nothing returning outbox_id
                """, {"id": outbox_id, "key": idempotency_key, "channel": channel, "event": event_type, "payload": json.dumps(payload or {})})
                created = bool(cursor.fetchall())
    except Exception as exc:
        return {"success": False, "status": "outbox_write_failed", "error_type": exc.__class__.__name__}, 503
    return {"success": True, "status": "created" if created else "duplicate", "outbox_id": outbox_id}, 201 if created else 200


def claim_pending_outbox(limit=10, database_url=None, connect_factory=None, *, event_types=None, owner_chat_id=None):
    from uuid import uuid4
    if owner_chat_id is not None and (not isinstance(owner_chat_id,str) or not owner_chat_id):
        return {"success":False,"status":"owner_chat_required","items":[]},400
    events=list(event_types) if event_types is not None else None
    if events is not None and any(str(e).startswith('private_ceo_') for e in events):
        return {"success":False,"status":"private_ceo_fenced_claim_required","items":[]},403
    # Fixed SQL only. Failed is not proof of non-delivery: old versions used it
    # for ambiguous network/parse outcomes. Only explicit Gmail retains its ABI.
    known_retry="""(o.payload_json#>>'{delivery_claim,version}'='charlie_outbox_claim_v1'
        and jsonb_typeof(o.payload_json#>'{delivery_claim,claim_id}')='string'
        and o.payload_json#>>'{delivery_claim,claim_id}' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
        and o.payload_json#>'{delivery_claim,attempt}'=to_jsonb(o.attempt_count)
        and o.payload_json#>>'{delivery_outcome,version}'='charlie_outbox_outcome_v1'
        and o.payload_json#>'{delivery_outcome,known_not_sent}'='true'::jsonb
        and o.payload_json#>'{delivery_outcome,uncertain}'='false'::jsonb
        and o.payload_json#>>'{delivery_outcome,status}'='failed'
        and o.payload_json#>>'{delivery_outcome,claim_id}'=o.payload_json#>>'{delivery_claim,claim_id}'
        and o.payload_json#>'{delivery_outcome,attempt}'=to_jsonb(o.attempt_count))"""
    retry_allowed="("+known_retry+" or (%(events)s::text[] is not null and o.event_type in ('private_email_admin','private_email_brief')))"
    source=""" from public.charlie_notification_outbox o
        left join public.charlie_owner_bindings b on b.status='active' and b.telegram_chat_id=%(owner_chat)s
        where o.status in ('pending','failed') and o.channel='telegram'
          and left(o.event_type,12)<>'private_ceo_' and jsonb_typeof(o.payload_json)='object'
          and (o.next_attempt_at is null or o.next_attempt_at<=clock_timestamp()) and o.attempt_count<5
          and ((%(events)s::text[] is null and o.event_type not in ('private_email_admin','private_email_brief'))
             or o.event_type=any(%(events)s::text[]))
          and (%(owner_chat)s::text is null
             or not (left(o.event_type,8)='private_' or o.payload_json ? 'private_text')
             or (b.binding_id is not null and o.recipient_key='owner' and o.payload_json->>'chat_id'=b.telegram_chat_id
               and (not o.payload_json ? 'binding_id' or o.payload_json->>'binding_id'=b.binding_id)))"""
    if events is not None and any(e in {'private_email_admin','private_email_brief'} for e in events):
        # Only the explicit existing email lane acquires the canonical source gate.
        # A stale card stays unclaimed; uncertainty is never a known-not-sent retry.
        from modules.charlie.email_store import EMAIL_OUTBOX_READY_SQL
        source += " and (o.event_type not in ('private_email_admin','private_email_brief') or ("+EMAIL_OUTBOX_READY_SQL+"))"
        retry_allowed=known_retry
    items,held=[],[]
    try:
        # Legacy context remains unchanged; only dedicated CEO contexts use the utility.
        with _connect(_database_url(database_url),connect_factory) as connection:
            with connection.cursor() as cursor:
                params={"limit":max(1,min(int(limit or 10),50)),"events":events,"owner_chat":owner_chat_id}
                cursor.execute("select o.outbox_id,o.event_type,o.attempt_count"+source+
                    " and o.status='failed' and not coalesce("+retry_allowed+",false) order by o.created_at,o.outbox_id limit 51",params)
                held=[{"outbox_id":row[0],"event_type":row[1],"attempt_count":row[2],
                       "status":"historical_failed_unknown_held","automatic_resend_allowed":False} for row in cursor.fetchall()]
                cursor.execute("select o.outbox_id,o.event_type,o.payload_json,o.attempt_count,clock_timestamp(),b.binding_id,b.telegram_chat_id"+
                    source+" and (o.status='pending' or coalesce("+retry_allowed+",false))"+
                    " order by o.created_at,o.outbox_id for update of o skip locked limit %(limit)s",params)
                for oid,event,payload,old_attempt,db_time,binding,chat in cursor.fetchall():
                    claim={"version":"charlie_outbox_claim_v1","claim_id":str(uuid4()),"attempt":old_attempt+1,
                           "claimed_at":_ceo_time(db_time).isoformat(),"canonical_binding_id":binding,"canonical_chat_id":chat}
                    cursor.execute("""update public.charlie_notification_outbox set status='sending',attempt_count=attempt_count+1,
                        payload_json=payload_json || jsonb_build_object('delivery_claim',%(claim)s::jsonb)
                        where outbox_id=%(id)s and status in ('pending','failed') and attempt_count=%(old)s returning outbox_id""",
                        {"id":oid,"old":old_attempt,"claim":json.dumps(claim)})
                    if not cursor.fetchone():raise ValueError('outbox_claim_changed')
                    items.append({"outbox_id":oid,"event_type":event,"payload":{**payload,'delivery_claim':claim},
                        "attempt_count":old_attempt+1,"claim_id":claim['claim_id'],"expected_attempt":old_attempt+1,
                        "claimed_at":claim['claimed_at'],"canonical_binding_id":binding,"canonical_chat_id":chat,
                        "private_owner_verified":owner_chat_id is not None and binding is not None and chat==owner_chat_id})
    except Exception as exc:
        return {"success":False,"status":"outbox_claim_failed","error_type":exc.__class__.__name__,"items":[]},503
    return {"success":True,"status":"ok","items":items,"held_unknown_failed":held[:50],
            "held_unknown_failed_truncated":len(held)>50},200


def complete_outbox(outbox_id, *, sent, error="", database_url=None, connect_factory=None, uncertain=False, delivery_receipt=None, expected_attempt=None, expected_claim_id=None):
    if (expected_attempt is None)!=(expected_claim_id is None):
        return {"success":False,"status":"outbox_claim_pair_required"},400
    if expected_attempt is not None and (type(expected_attempt) is not int or expected_attempt<1 or not _ceo_uuid(expected_claim_id)):
        return {"success":False,"status":"outbox_claim_pair_invalid"},400
    try:
        # Preserve the legacy connection/API; fenced callers add durable outcomes.
        with _connect(_database_url(database_url),connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""update public.charlie_notification_outbox
                    set status=case when %(uncertain)s then 'dead_letter' when %(sent)s then 'sent' when attempt_count>=5 then 'dead_letter' else 'failed' end,
                        sent_at=case when %(sent)s and not %(uncertain)s then clock_timestamp() else sent_at end,
                        next_attempt_at=case when %(sent)s or %(uncertain)s or attempt_count>=5 then null
                            else clock_timestamp()+make_interval(secs=>least(900,30*power(2,attempt_count)::int)) end,
                        last_error=%(error)s,
                        payload_json=(case when %(receipt)s::jsonb is null then payload_json
                            else payload_json || jsonb_build_object('delivery_receipt',%(receipt)s::jsonb) end)
                        || (case when %(attempt)s::integer is null then '{}'::jsonb else jsonb_build_object(
                            'delivery_outcome',jsonb_build_object('version','charlie_outbox_outcome_v1',
                            'claim_id',%(claim_id)s,'attempt',%(attempt)s,'observed_at',clock_timestamp(),
                            'status',case when %(uncertain)s then 'dead_letter' when %(sent)s then 'sent' when attempt_count>=5 then 'dead_letter' else 'failed' end,
                            'uncertain',%(uncertain)s,'known_not_sent',not %(sent)s and not %(uncertain)s)) end)
                    where outbox_id=%(id)s and left(event_type,12)<>'private_ceo_'
                      and (%(attempt)s::integer is null or (status='sending' and attempt_count=%(attempt)s
                        and payload_json#>>'{delivery_claim,version}'='charlie_outbox_claim_v1'
                        and payload_json#>'{delivery_claim,attempt}'=to_jsonb(%(attempt)s::integer)
                        and payload_json#>>'{delivery_claim,claim_id}'=%(claim_id)s))
                    returning status""", {"sent":bool(sent),"uncertain":bool(uncertain),"error":str(error or '')[:1000],
                    "receipt":json.dumps(delivery_receipt) if delivery_receipt is not None else None,"id":outbox_id,
                    "attempt":expected_attempt,"claim_id":expected_claim_id})
                row=cursor.fetchone()
    except Exception as exc:
        return {"success":False,"status":"outbox_complete_failed","error_type":exc.__class__.__name__},503
    return {"success":bool(row),"status":row[0] if row else ('not_found' if expected_attempt is None else 'not_found_or_claim_denied')},200 if row else (404 if expected_attempt is None else 409)


def mission_outbox_delivery(mission_id, limit=20, database_url=None, connect_factory=None):
    """Read-only per-mission audit; pending/queued never means delivered."""
    mission_id=str(mission_id or "").strip()
    if not mission_id:
        return {"success":False,"status":"mission_id_required","items":[]},400
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""select outbox_id,idempotency_key,event_type,status,attempt_count,
                    next_attempt_at,last_error,created_at,sent_at,payload_json
                    from public.charlie_notification_outbox where payload_json->>'mission_id'=%(mission_id)s
                    order by created_at desc limit %(limit)s""",
                    {"mission_id":mission_id,"limit":max(1,min(int(limit or 20),100))})
                rows=cursor.fetchall()
    except Exception as exc:
        return {"success":False,"status":"mission_outbox_delivery_failed","error_type":exc.__class__.__name__,"items":[]},503
    items=[]
    for row in rows:
        payload=row[9] if isinstance(row[9],dict) else {}
        claim=payload.get("delivery_claim") if isinstance(payload.get("delivery_claim"),dict) else {}
        claim_time_known=_private_outbox_time_known(claim.get("claimed_at"))
        items.append({"outbox_id":row[0],"idempotency_key":row[1],"event_type":row[2],"status":row[3],
            "attempt_count":row[4],"next_attempt_at":row[5].isoformat() if hasattr(row[5],"isoformat") else row[5],
            "last_error":row[6],"created_at":row[7].isoformat() if hasattr(row[7],"isoformat") else row[7],
            "sent_at":row[8].isoformat() if hasattr(row[8],"isoformat") else row[8],
            "notification_fingerprint":payload.get("notification_fingerprint",""),
            "claim_id":claim.get("claim_id") if _ceo_uuid(claim.get("claim_id")) else None,
            "claim_time_known":claim_time_known,"delivery_receipt_present":isinstance(payload.get("delivery_receipt"),dict),
            "delivery_state":("sending_unknown_held" if row[3]=='sending' and not claim_time_known else "failed_unknown_held" if row[3]=='failed' and not _private_outbox_known_not_sent(payload,row[4]) else row[3]),
            "automatic_resend_allowed":row[3] in ('pending','ceo_pending','ceo_failed') or (row[3]=='failed' and _private_outbox_known_not_sent(payload,row[4]))})
    return {"success":True,"status":"mission_outbox_delivery_ready","mission_id":mission_id,"items":items},200


def executive_scorecard(database_url=None, connect_factory=None):
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    select
                      count(*) filter (where status = 'active') as active_goals,
                      (select count(*) from public.charlie_recovery_cases where status in ('scheduled','running')),
                      (select count(*) from public.charlie_control_commands where status = 'failed'),
                      (select count(*) from public.charlie_notification_outbox where status in ('failed','dead_letter')),
                      (select count(*) from public.charlie_capability_trust where tier in ('delegated','auto'))
                    from public.charlie_executive_goals
                """)
                row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "executive_scorecard_failed", "error_type": exc.__class__.__name__}, 503
    return {"success": True, "status": "executive_scorecard_ready", "active_goals": row[0], "open_recoveries": row[1], "failed_commands": row[2], "notification_failures": row[3], "trusted_capabilities": row[4],
            "legacy_counters_scope": "unattributed_global_not_owner_authority",
            "hosted_ceo": _ceo_scorecard_observation(database_url, connect_factory)}, 200


def _ceo_scorecard_observation(database_url=None, connect_factory=None):
    """Safe counters on the existing guarded status path; never enable work."""
    from modules.charlie.private_policy import private_policy
    from modules.charlie.private_store import stable_id
    from modules.oom_sakkie.model_budget import budget_status

    policy = private_policy()
    result = {"configured_owner": bool(policy.get("enabled")),
              "model": policy.get("llm_model"),
              "llm_enabled": bool(policy.get("llm_enabled")),
              "worker": {"success": False, "status": "private_owner_not_configured"}}
    if policy.get("enabled"):
        binding = stable_id("OWNER", policy["owner_user_id"], policy["owner_chat_id"])
        observed, code = read_ceo_worker_status(binding, database_url=database_url,
                                               connect_factory=connect_factory)
        # The store projection is bounded coordination metadata, without text,
        # credentials, email rows or a business-completion claim.
        result["worker"] = {**observed, "http_status": code}
    try:
        budget = budget_status()
        allowed = ("available", "status", "day", "timezone", "cap_micro_usd",
                   "spent_micro_usd", "reserved_micro_usd", "remaining_micro_usd",
                   "reason_counts", "reason")
        result["model_budget"] = {key: budget[key] for key in allowed if key in budget}
    except Exception:
        result["model_budget"] = {"available": False, "reason": "budget_status_unavailable"}
    return result


def record_capability_outcome(capability_key, *, clean_pass=False, recovered=False, escaped_defect=False, human_edit=False, rollback=False, evidence_version="", database_url=None, connect_factory=None):
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_capability_trust (
                        capability_key, runs, clean_passes, recoveries, escaped_defects,
                        human_edits, rollbacks, evidence_version, last_result, last_evaluated_at
                    ) values (%(key)s, 1, %(pass)s, %(recovery)s, %(defect)s, %(edit)s,
                              %(rollback)s, %(version)s, %(result)s, now())
                    on conflict (capability_key) do update set
                        runs = charlie_capability_trust.runs + 1,
                        clean_passes = charlie_capability_trust.clean_passes + excluded.clean_passes,
                        recoveries = charlie_capability_trust.recoveries + excluded.recoveries,
                        escaped_defects = charlie_capability_trust.escaped_defects + excluded.escaped_defects,
                        human_edits = charlie_capability_trust.human_edits + excluded.human_edits,
                        rollbacks = charlie_capability_trust.rollbacks + excluded.rollbacks,
                        evidence_version = excluded.evidence_version,
                        last_result = excluded.last_result,
                        last_evaluated_at = now(), updated_at = now()
                    returning runs, clean_passes, recoveries, escaped_defects, human_edits, rollbacks
                """, {
                    "key": capability_key, "pass": int(bool(clean_pass)), "recovery": int(bool(recovered)),
                    "defect": int(bool(escaped_defect)), "edit": int(bool(human_edit)), "rollback": int(bool(rollback)),
                    "version": evidence_version, "result": "pass" if clean_pass else "recovered" if recovered else "fail",
                })
                row = cursor.fetchone()
                from modules.charlie.executive_control import capability_tier
                tier = capability_tier({"runs": row[0], "clean_passes": row[1], "recoveries": row[2], "escaped_defects": row[3], "human_edits": row[4], "rollbacks": row[5]})
                cursor.execute("update public.charlie_capability_trust set tier = %(tier)s where capability_key = %(key)s", {"tier": tier, "key": capability_key})
    except Exception as exc:
        return {"success": False, "status": "capability_outcome_write_failed", "error_type": exc.__class__.__name__}, 503
    return {"success": True, "status": "ok", "capability_key": capability_key, "tier": tier, "runs": row[0]}, 200


def list_capability_trust(limit=50, database_url=None, connect_factory=None):
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    select capability_key,runs,clean_passes,recoveries,escaped_defects,
                           human_edits,rollbacks,tier,last_result,evidence_version,last_evaluated_at
                    from public.charlie_capability_trust
                    order by runs desc, capability_key limit %(limit)s
                """, {"limit": max(1, min(int(limit or 50), 200))})
                rows = cursor.fetchall()
    except Exception as exc:
        return {"success": False, "status": "capability_trust_read_failed", "error_type": exc.__class__.__name__, "capabilities": []}, 503
    return {"success": True, "status": "capability_trust_ready", "capabilities": [{
        "capability_key": row[0], "runs": row[1], "clean_passes": row[2], "recoveries": row[3],
        "escaped_defects": row[4], "human_edits": row[5], "rollbacks": row[6], "tier": row[7],
        "last_result": row[8], "evidence_version": row[9], "last_evaluated_at": row[10].isoformat() if row[10] else None,
    } for row in rows]}, 200


def register_eval_spec(spec, database_url=None, connect_factory=None):
    spec = spec if isinstance(spec, dict) else {}
    mission_class = str(spec.get("mission_class") or "").strip()
    version = str(spec.get("version") or "").strip()
    if not mission_class or not version:
        return {"success": False, "status": "mission_class_and_version_required"}, 400
    eval_id = "EVAL-" + hashlib.sha256(f"{mission_class}:{version}".encode("utf-8")).hexdigest()[:20].upper()
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_eval_registry
                        (eval_id, mission_class, version, status, scenarios_json, required_gates_json, minimum_pass_rate)
                    values (%(id)s, %(mission_class)s, %(version)s, 'active', %(scenarios)s::jsonb, %(gates)s::jsonb, %(minimum)s)
                    on conflict (mission_class, version) do update set
                        scenarios_json = excluded.scenarios_json,
                        required_gates_json = excluded.required_gates_json,
                        minimum_pass_rate = excluded.minimum_pass_rate,
                        updated_at = now()
                    returning eval_id
                """, {
                    "id": eval_id, "mission_class": mission_class, "version": version,
                    "scenarios": json.dumps(spec.get("scenarios") or []),
                    "gates": json.dumps(spec.get("required_gates") or []),
                    "minimum": float(spec.get("minimum_pass_rate") if spec.get("minimum_pass_rate") is not None else 1),
                })
                row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "eval_registry_write_failed", "error_type": exc.__class__.__name__}, 503
    return {"success": bool(row), "status": "ok", "eval_id": row[0] if row else eval_id}, 200


def record_research_observation(observation, database_url=None, connect_factory=None):
    observation = observation if isinstance(observation, dict) else {}
    if observation.get("auto_activate") is not False or observation.get("owner_review_required") is not True:
        return {"success": False, "status": "owner_review_boundary_required"}, 400
    database_url = _database_url(database_url)
    try:
        with _connect(database_url, connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_research_radar (
                        research_id, business_area, topic, source_url, source_kind,
                        observed_at, summary, applicability, metadata_json
                    ) values (%(id)s, %(area)s, %(topic)s, %(url)s, %(kind)s,
                              %(observed)s, %(summary)s, %(applicability)s, %(metadata)s::jsonb)
                    on conflict (business_area, topic, source_url) do update set
                        observed_at = excluded.observed_at, summary = excluded.summary,
                        applicability = excluded.applicability, metadata_json = excluded.metadata_json
                    returning research_id
                """, {
                    "id": observation.get("research_id"), "area": observation.get("business_area"),
                    "topic": observation.get("topic"), "url": observation.get("source_url"),
                    "kind": observation.get("source_kind"), "observed": observation.get("observed_at"),
                    "summary": observation.get("summary"), "applicability": observation.get("applicability"),
                    "metadata": json.dumps({"owner_review_required": True, "auto_activate": False}),
                })
                row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "research_radar_write_failed", "error_type": exc.__class__.__name__}, 503
    return {"success": bool(row), "status": "recorded_for_owner_review", "research_id": row[0] if row else ""}, 200


def _policy_row(row):
    return {"policy_id": row[0], "capability": row[1], "scope": row[2] or {}, "authority_tier": row[3], "enabled": row[4], "expires_at": row[5].isoformat() if row[5] else None, "max_actions": row[6], "max_cost": float(row[7] or 0), "rollback_required": row[8], "deterministic_gate_required": row[9], "metadata": row[10] or {}}


def _goal_row(row):
    return {"goal_id": row[0], "title": row[1], "objective": row[2], "business_area": row[3], "priority": row[4], "status": row[5], "success_metrics": row[6] or [], "constraints": row[7] or [], "created_by": row[8], "created_at": row[9].isoformat(), "updated_at": row[10].isoformat()}


def load_manager_dependency_policy(policy_id, *, database_url=None, connect_factory=None):
    """Read one named intake policy, never goals, unrelated policies or missions."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", str(policy_id or "")):
        return {"success": False, "status": "intake_policy_id_invalid", "policies": []}, 400
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute("SET LOCAL statement_timeout='3000ms'")
                cursor.execute("SET LOCAL lock_timeout='1000ms'")
                cursor.execute("""
                    select policy_id, capability, scope_json, authority_tier, enabled,
                           expires_at, max_actions, max_cost, rollback_required,
                           deterministic_gate_required, metadata_json
                    from public.charlie_delegation_policies
                    where policy_id = %s and capability = 'core.manager_dependency_intake'
                      and enabled = true and expires_at > now() limit 2
                """, (policy_id,))
                policies = [_policy_row(row) for row in cursor.fetchall()]
            connection.rollback()
    except Exception as exc:
        return {"success": False, "status": "intake_policy_read_failed",
                "error_type": type(exc).__name__, "policies": []}, 503
    if len(policies) != 1:
        return {"success": False, "status": "intake_policy_not_current", "policies": []}, 409
    return {"success": True, "status": "intake_policy_current", "policies": policies}, 200


# Fixed CEO coordination only. A tick lease never authorizes a model or effect.
_CEO_WORKER_KEY = "charlie-ceo-v1"
_CEO_POLICY_CAPABILITY = "charlie.ceo.worker"
# Closed source types only. Resource/goal ownership comes from the current
# reviewed owner-bound policy plus canonical records, never source installation.
_CEO_SUPPORTED_CAPABILITIES = frozenset(('charlie.ceo.worker', 'github_pr_scope_read', 'core_engineering_task', 'read_email_admin', 'read_admin_work_items', 'read_admin_work_item', 'read_mission', 'read_order', 'read_pig', 'read_sam_conversation', 'read_core_status', 'read_queue', 'read_blocked', 'read_workforce', 'read_analyst', 'read_decisions', 'read_trust', 'read_business_status', 'read_sam_status', 'read_beacon_status', 'read_orders_status', 'read_farm_status', 'private_ceo_notify'))
_CEO_GITHUB_RESOURCE = "github_repository:Crewless9086/amadeus-pig-tracking-system"
_CEO_SCOPE_KEYS = frozenset(("version", "binding_id", "allowed_capabilities",
                             "allowed_resource_ids", "allowed_goal_ids"))
_CEO_IDENTITY_KEYS = frozenset(("service_id", "source_revision", "instance_id", "process_nonce"))
_CEO_LEASE_KEYS = _CEO_IDENTITY_KEYS | frozenset(("binding_id", "lease_id", "generation",
                                                 "policy_scope_sha256"))
_CEO_ERRORS = frozenset(("", "worker_identity_denied", "owner_binding_inactive",
    "policy_scope_denied", "policy_revoked", "budget_held", "source_unavailable",
    "cycle_deadline_exceeded", "lease_expired", "lease_lost", "db_unavailable",
    "delivery_uncertain", "cycle_internal_failure"))
_CEO_COUNTS = frozenset(("processed_count", "deferred_count", "failed_count",
                         "blocked_count", "notification_queued_count"))


def _ceo_identifier(value):
    import re
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,159}", value))


def _ceo_uuid(value):
    from uuid import UUID
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _ceo_identity(value):
    import re
    return (isinstance(value, dict) and set(value) == _CEO_IDENTITY_KEYS
        and isinstance(value["service_id"], str)
        and bool(re.fullmatch(r"srv-[a-z0-9]{1,124}", value["service_id"]))
        and isinstance(value["source_revision"], str)
        and bool(re.fullmatch(r"[0-9a-f]{40}", value["source_revision"]))
        and isinstance(value["instance_id"], str) and len(value["instance_id"]) <= 200
        and bool(re.fullmatch(re.escape(value["service_id"]) + r"-[a-z0-9-]+", value["instance_id"]))
        and _ceo_uuid(value["process_nonce"]))


def _ceo_lease(value):
    import re
    return (isinstance(value, dict) and set(value) == _CEO_LEASE_KEYS
        and _ceo_identifier(value["binding_id"])
        and _ceo_identity({key: value[key] for key in _CEO_IDENTITY_KEYS})
        and _ceo_uuid(value["lease_id"])
        and type(value["generation"]) is int and 0 < value["generation"] < 2**63
        and isinstance(value["policy_scope_sha256"], str)
        and bool(re.fullmatch(r"[0-9a-f]{64}", value["policy_scope_sha256"])))


def _ceo_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("ceo_database_time_invalid")
    return value


def _ceo_scope(scope, binding_id):
    if (not isinstance(scope, dict) or set(scope) != _CEO_SCOPE_KEYS
            or scope.get("version") != "charlie_ceo_scope_v1"
            or scope.get("binding_id") != binding_id):
        raise ValueError("ceo_scope_invalid")
    for key in ("allowed_capabilities", "allowed_resource_ids", "allowed_goal_ids"):
        values = scope[key]
        if (not isinstance(values, list) or len(values) > 100
                or any(not _ceo_identifier(item) for item in values)
                or len(set(values)) != len(values)):
            raise ValueError("ceo_scope_invalid")
    if not set(scope["allowed_capabilities"]) <= _CEO_SUPPORTED_CAPABILITIES:
        raise ValueError("policy_scope_denied")
    if "github_pr_scope_read" in scope["allowed_capabilities"] and _CEO_GITHUB_RESOURCE not in scope["allowed_resource_ids"]:
        raise ValueError("policy_scope_denied")
    if (_CEO_POLICY_CAPABILITY not in scope["allowed_capabilities"]
            or not scope["allowed_resource_ids"]):
        raise ValueError("ceo_scope_invalid")
    # Array order is part of the reviewed scope; never sort or widen its lists.
    return hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def _ceo_policy_contract(state, policy, owner_status, binding_id, identity, db_now):
    from decimal import Decimal, InvalidOperation
    if state.get("enabled") is not True:
        raise ValueError("worker_disabled")
    try:
        activated = _ceo_time(state.get("activated_at"))
    except (TypeError, ValueError):
        raise ValueError("policy_scope_denied") from None
    if activated > db_now:
        raise ValueError("policy_scope_denied")
    if owner_status != "active":
        raise ValueError("owner_binding_inactive")
    if identity is not None and (identity["service_id"] != state.get("expected_service_id")
            or identity["source_revision"] != state.get("expected_source_revision")):
        raise ValueError("worker_identity_denied")
    if (policy.get("policy_id") != state.get("policy_id")
            or policy.get("capability") != _CEO_POLICY_CAPABILITY
            or policy.get("enabled") is not True
            or (policy.get("expires_at") is not None and _ceo_time(policy["expires_at"]) <= db_now)):
        raise ValueError("policy_revoked")
    scope = policy.get("scope_json")
    try:
        scope_digest = _ceo_scope(scope, binding_id)
    except ValueError:
        raise ValueError("policy_scope_denied") from None
    if scope_digest != state.get("policy_scope_sha256"):
        raise ValueError("policy_scope_denied")
    if (policy.get("authority_tier") not in ("auto", "charlie_delegated")
            or type(policy.get("max_actions")) is not int or policy["max_actions"] < 0
            or type(policy.get("rollback_required")) is not bool
            or type(policy.get("deterministic_gate_required")) is not bool):
        raise ValueError("policy_scope_denied")
    try:
        max_cost = Decimal(str(policy.get("max_cost")))
        if not max_cost.is_finite() or max_cost < 0:
            raise ValueError("policy_scope_denied")
    except (InvalidOperation, TypeError):
        raise ValueError("policy_scope_denied") from None
    return {"policy_id": policy["policy_id"], "activated_at": activated.isoformat(), "capability": policy["capability"],
        "scope": scope, "scope_sha256": state["policy_scope_sha256"],
        "authority_tier": policy["authority_tier"], "expires_at": policy.get("expires_at"),
        "max_actions": policy["max_actions"], "max_cost": str(max_cost),
        "rollback_required": policy["rollback_required"],
        "deterministic_gate_required": policy["deterministic_gate_required"],
        "lease_authority": "coordination_only_no_model_or_business_effect",
        "action_requirements": ["current_typed_scope_resource_goal_and_max_cost_gate",
            "existing_record_control_command_before_eligible_internal_action",
            "existing_budgeted_urlopen_reservation_before_every_paid_model_POST",
            "current_required_deterministic_gate_and_rollback_contract",
            "supported_capability_registry_and_current_goal_resource_ownership"]}


def _ceo_fence_matches(state, lease):
    return (state.get("binding_id") == lease["binding_id"]
        and state.get("worker_key") == _CEO_WORKER_KEY
        and str(state.get("lease_id")) == lease["lease_id"]
        and state.get("generation") == lease["generation"]
        and state.get("owner_instance_id") == lease["instance_id"]
        and str(state.get("owner_process_nonce")) == lease["process_nonce"]
        and state.get("expected_service_id") == lease["service_id"]
        and state.get("expected_source_revision") == lease["source_revision"]
        and state.get("policy_scope_sha256") == lease["policy_scope_sha256"])


def _ceo_outcome(outcome):
    import re
    if (not isinstance(outcome, dict)
            or set(outcome) != {"status", "error_code", "counts", "sweep_completed"}
            or outcome["status"] not in ("succeeded", "partial", "failed")
            or not isinstance(outcome["error_code"], str)
            or outcome["error_code"] not in _CEO_ERRORS
            or type(outcome["sweep_completed"]) is not bool
            or not isinstance(outcome["counts"], dict)
            or not set(outcome["counts"]) <= _CEO_COUNTS | {"result_sha256"}):
        return False
    if outcome["status"] == "succeeded" and outcome["error_code"]:
        return False
    if outcome["sweep_completed"] and outcome["status"] != "succeeded":
        return False
    for key, value in outcome["counts"].items():
        if key == "result_sha256":
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                return False
        elif type(value) is not int or not 0 <= value <= 999999:
            return False
    return True


def _ceo_append_tick_event(cursor, state, db_now, *, interrupted=False, outcome=None):
    """Use existing normalization and event ledger inside the SAME lease transaction."""
    from modules.charlie.operational_events import build_event
    kind = "interrupted" if interrupted else "finished"
    payload = {"generation": state["generation"], "lease_id": str(state["lease_id"]),
        "status": "expired" if interrupted else outcome["status"],
        "error_code": "lease_expired" if interrupted else outcome["error_code"],
        "counts": {} if interrupted else outcome["counts"]}
    key = f"charlie-ceo:{state['binding_id']}:{state['generation']}:{state['lease_id']}:{kind}"
    ready = build_event({"event_type": "charlie_ceo_tick_" + kind,
        "domain": "missions", "aggregate_type": "charlie_executive_worker",
        "aggregate_id": state["binding_id"], "source_system": "charlie_ceo_worker",
        "source_record_id": str(state["lease_id"]), "authority_tier": "observe",
        "privacy_class": "owner_private", "actor_type": "worker",
        "actor_id": state["owner_instance_id"] + ":" + str(state["owner_process_nonce"]),
        "correlation_id": str(state["lease_id"]), "idempotency_key": key,
        "occurred_at": db_now.isoformat(), "payload": payload,
        "provenance": {"source_ref": "app_private.charlie_executive_worker_state:" + state["binding_id"]}},
        recorded_at=db_now.isoformat())
    if ready.get("accepted") is not True:
        raise ValueError("ceo_event_invalid")
    event = ready["event"]
    cursor.execute("""
        insert into public.operational_events (
            event_id,idempotency_key,schema_version,event_type,domain,aggregate_type,aggregate_id,
            source_system,source_record_id,authority_tier,privacy_class,actor_type,actor_id,
            correlation_id,causation_id,occurred_at,recorded_at,freshness_at,payload_json,provenance_json
        ) values (
            %(event_id)s,%(idempotency_key)s,%(schema_version)s,%(event_type)s,%(domain)s,%(aggregate_type)s,%(aggregate_id)s,
            %(source_system)s,%(source_record_id)s,%(authority_tier)s,%(privacy_class)s,%(actor_type)s,%(actor_id)s,
            %(correlation_id)s,%(causation_id)s,%(occurred_at)s,%(recorded_at)s,%(freshness_at)s,%(payload)s::jsonb,%(provenance)s::jsonb
        ) on conflict (idempotency_key) do nothing returning event_id
    """, {**event, "payload": json.dumps(event["payload"]), "provenance": json.dumps(event["provenance"])})
    row = cursor.fetchone()
    if row:
        return row[0]
    # An existing event with this generation/fence is not a license to rewrite
    # lease history. Refuse every conflict rather than partially compare it.
    raise ValueError("ceo_event_replay_conflict")


def _ceo_store_operation(operation, binding_id, *, identity=None, lease=None, outcome=None,
                         wake_reason=None, database_url=None, connect_factory=None):
    from uuid import uuid4
    candidate = None
    write_attempted = False
    response = None
    try:
        with _ceo_bounded_connection(database_url, connect_factory, read_only=operation == "status") as connection:
            if connection.autocommit is not False:
                raise ValueError("ceo_transaction_required")
            with connection.cursor() as cursor:
                query = """
                    select row_to_json(s), json_build_object(
                        'policy_id',p.policy_id,'capability',p.capability,'scope_json',p.scope_json,
                        'authority_tier',p.authority_tier,'enabled',p.enabled,'expires_at',p.expires_at,
                        'max_actions',p.max_actions,'max_cost',p.max_cost,'rollback_required',p.rollback_required,
                        'deterministic_gate_required',p.deterministic_gate_required), b.status
                    from app_private.charlie_executive_worker_state s
                    join public.charlie_owner_bindings b on b.binding_id = s.binding_id
                    join public.charlie_delegation_policies p on p.policy_id = s.policy_id
                    where s.binding_id = %(binding_id)s and s.worker_key = 'charlie-ceo-v1'
                """
                if operation != "status":
                    query += " for update of s, p, b"
                cursor.execute(query, {"binding_id": binding_id})
                row = cursor.fetchone()
                if row is None:
                    return {"success": False, "status": "ceo_worker_not_configured"}, 409
                state, policy, owner_status = row
                cursor.execute("select clock_timestamp()")
                db_now = _ceo_time(cursor.fetchone()[0])
                policy_error = ""
                try:
                    contract = _ceo_policy_contract(state, policy, owner_status, binding_id, identity, db_now)
                except ValueError as exc:
                    policy_error = str(exc)
                    contract = None
                if operation == "status":
                    fields = ("binding_id", "worker_key", "enabled", "activated_at", "generation", "lease_id",
                        "owner_instance_id", "owner_process_nonce", "expected_service_id",
                        "expected_source_revision", "claimed_at", "heartbeat_at", "lease_until",
                        "cycle_deadline_at", "next_tick_at", "next_sweep_at", "wake_pending",
                        "last_cycle_id", "last_completed_at", "last_status", "last_error_code",
                        "last_result_json", "consecutive_failures", "updated_at")
                    result = {key: state.get(key) for key in fields}
                    reconciliation = None
                    if lease is not None:
                        if _ceo_fence_matches(state, lease):
                            reconciliation = ("expired" if _ceo_time(state["lease_until"]) <= db_now
                                else "deadline_elapsed_cleanup_only" if _ceo_time(state["cycle_deadline_at"]) <= db_now
                                else "owned")
                        elif str(state.get("last_cycle_id")) == lease["lease_id"]:
                            reconciliation = ("finished" if state.get("last_status") in ("succeeded", "partial", "failed")
                                and state.get("last_completed_at") is not None else "interrupted")
                        else:
                            reconciliation = "not_owned_or_superseded"
                    response = {"success": True, "status": "ceo_worker_status",
                        "worker": result, "current_policy_status": policy_error or "current",
                        "reconciliation": reconciliation, "db_observed_at": db_now.isoformat()}
                    connection.rollback()
                elif operation == "wake":
                    if policy_error:
                        return {"success": False, "status": policy_error}, 403
                    write_attempted = True
                    cursor.execute("""
                        with db as materialized (select clock_timestamp() as ts)
                        update app_private.charlie_executive_worker_state
                        set wake_pending = true, next_tick_at = least(next_tick_at, db.ts),
                            updated_at = db.ts from db
                        where binding_id = %(binding_id)s and worker_key = 'charlie-ceo-v1'
                          and exists (select 1 from public.charlie_delegation_policies p
                              where p.policy_id=charlie_executive_worker_state.policy_id
                              and p.enabled and (p.expires_at is null or p.expires_at > db.ts))
                        returning wake_pending
                    """, {"binding_id": binding_id, "now": db_now})
                    if cursor.fetchone() != (True,):
                        raise ValueError("ceo_wake_update_missing")
                    response = {"success": True, "status": "ceo_wake_pending",
                                "binding_id": binding_id, "reason": wake_reason}
                elif operation == "claim":
                    if policy_error:
                        return {"success": False, "status": policy_error}, 403
                    generation = state.get("generation")
                    if type(generation) is not int or not 0 <= generation < 2**63 - 1:
                        raise ValueError("ceo_generation_invalid")
                    candidate = dict(identity, binding_id=binding_id, lease_id=str(uuid4()),
                        generation=generation + 1, policy_scope_sha256=state["policy_scope_sha256"])
                    if state.get("lease_id") is not None:
                        if _ceo_time(state["lease_until"]) > db_now:
                            return {"success": False, "status": "ceo_worker_busy"}, 409
                        write_attempted = True
                        interrupted_event = _ceo_append_tick_event(cursor, state, db_now, interrupted=True)
                    else:
                        interrupted_event = None
                    if (_ceo_time(state["next_tick_at"]) > db_now
                            and state.get("wake_pending") is not True and interrupted_event is None):
                        return {"success": False, "status": "ceo_tick_not_due"}, 200
                    write_attempted = True
                    cursor.execute("""
                        with db as materialized (select clock_timestamp() as ts)
                        update app_private.charlie_executive_worker_state
                        set generation = %(generation)s, lease_id = %(lease_id)s::uuid,
                            owner_instance_id = %(instance_id)s, owner_process_nonce = %(process_nonce)s::uuid,
                            claimed_at = db.ts, heartbeat_at = db.ts,
                            cycle_deadline_at = db.ts + interval '90 seconds',
                            lease_until = db.ts + interval '120 seconds',
                            wake_pending = false, updated_at = db.ts,
                            last_status = case when %(expired)s then 'expired' else last_status end,
                            last_error_code = case when %(expired)s then 'lease_expired' else last_error_code end,
                            last_cycle_id = case when %(expired)s then lease_id else last_cycle_id end,
                            last_result_json = case when %(expired)s then '{}'::jsonb else last_result_json end,
                            consecutive_failures = case when %(expired)s then least(1000000,consecutive_failures+1)
                                else consecutive_failures end
                        from db
                        where binding_id = %(binding_id)s and worker_key = 'charlie-ceo-v1'
                          and generation = %(previous_generation)s
                          and (lease_id is null or lease_until <= db.ts)
                          and exists (select 1 from public.charlie_delegation_policies p
                              where p.policy_id=charlie_executive_worker_state.policy_id
                              and p.enabled and (p.expires_at is null or p.expires_at > db.ts))
                        returning lease_id,claimed_at,cycle_deadline_at,lease_until
                    """, dict(candidate, now=db_now, previous_generation=generation,
                              expired=interrupted_event is not None))
                    actual = cursor.fetchone()
                    if not actual:
                        raise ValueError("ceo_claim_update_missing")
                    response = {"success": True, "status": "ceo_tick_claimed", "lease": candidate,
                        "policy_contract": contract, "prior_wake_pending": state["wake_pending"],
                        "interrupted_event_id": interrupted_event,
                        "sweep_due": state["wake_pending"] or _ceo_time(state["next_sweep_at"]) <= db_now,
                        "claimed_at": _ceo_time(actual[1]).isoformat(),
                        "cycle_deadline_at": _ceo_time(actual[2]).isoformat(),
                        "lease_until": _ceo_time(actual[3]).isoformat()}
                else:
                    if not _ceo_fence_matches(state, lease):
                        return {"success": False, "status": "ceo_lease_lost"}, 409
                    deadline_passed = _ceo_time(state["cycle_deadline_at"]) <= db_now
                    lease_expired = _ceo_time(state["lease_until"]) <= db_now
                    if operation == "heartbeat":
                        if policy_error or deadline_passed or lease_expired:
                            return {"success": False, "status": policy_error or "ceo_deadline_or_lease_expired"}, 409
                        write_attempted = True
                        cursor.execute("""
                            with db as materialized (select clock_timestamp() as ts)
                            update app_private.charlie_executive_worker_state
                            set heartbeat_at = db.ts, updated_at = db.ts from db
                            where binding_id = %(binding_id)s and worker_key = 'charlie-ceo-v1'
                              and generation = %(generation)s and lease_id = %(lease_id)s::uuid
                              and owner_instance_id = %(instance_id)s
                              and owner_process_nonce = %(process_nonce)s::uuid
                              and cycle_deadline_at > db.ts and lease_until > db.ts
                              and exists (select 1 from public.charlie_delegation_policies p
                                  where p.policy_id=charlie_executive_worker_state.policy_id
                                  and p.enabled and (p.expires_at is null or p.expires_at > db.ts))
                            returning lease_id,heartbeat_at
                        """, dict(lease, now=db_now))
                        actual = cursor.fetchone()
                        if not actual:
                            raise ValueError("ceo_heartbeat_update_missing")
                        response = {"success": True, "status": "ceo_heartbeat_recorded",
                            "lease": lease, "policy_contract": contract,
                            "heartbeat_at": _ceo_time(actual[1]).isoformat()}
                    elif operation == "finish":
                        if lease_expired:
                            return {"success": False, "status": "ceo_lease_expired_interrupted_only"}, 409
                        cleanup_error = policy_error or ("cycle_deadline_exceeded" if deadline_passed else "")
                        if cleanup_error and (outcome["status"] != "failed"
                                or outcome["error_code"] != ("policy_revoked" if cleanup_error == "worker_disabled" else cleanup_error)):
                            return {"success": False, "status": "ceo_failed_cleanup_required",
                                    "required_error_code": "policy_revoked" if cleanup_error == "worker_disabled" else cleanup_error}, 409
                        write_attempted = True
                        event_id = _ceo_append_tick_event(cursor, state, db_now, outcome=outcome)
                        cursor.execute("""
                            with db as materialized (select clock_timestamp() as ts)
                            update app_private.charlie_executive_worker_state
                            set last_cycle_id = lease_id, last_completed_at = db.ts,
                                last_status = %(status)s, last_error_code = %(error_code)s,
                                last_result_json = %(result)s::jsonb,
                                consecutive_failures = case when %(status)s = 'succeeded' then 0
                                    else least(1000000, consecutive_failures + 1) end,
                                next_tick_at = case when wake_pending then db.ts
                                    else db.ts + interval '60 seconds' end,
                                next_sweep_at = case when %(sweep)s then db.ts + interval '900 seconds'
                                    else next_sweep_at end,
                                lease_id = null, owner_instance_id = null, owner_process_nonce = null,
                                lease_until = null, cycle_deadline_at = null, updated_at = db.ts
                            from db
                            where binding_id = %(binding_id)s and worker_key = 'charlie-ceo-v1'
                              and generation = %(generation)s and lease_id = %(lease_id)s::uuid
                              and owner_instance_id = %(instance_id)s
                              and owner_process_nonce = %(process_nonce)s::uuid
                              and lease_until > db.ts
                              and (%(cleanup)s or (cycle_deadline_at > db.ts and exists (
                                  select 1 from public.charlie_delegation_policies p
                                  where p.policy_id=charlie_executive_worker_state.policy_id
                                  and p.enabled and (p.expires_at is null or p.expires_at > db.ts))))
                            returning last_cycle_id
                        """, dict(lease, now=db_now, status=outcome["status"],
                            error_code=outcome["error_code"], result=json.dumps(outcome["counts"]),
                            sweep=outcome["sweep_completed"], cleanup=bool(cleanup_error)))
                        if not cursor.fetchone():
                            raise ValueError("ceo_finish_update_missing")
                        response = {"success": True, "status": "ceo_tick_finished", "lease": lease,
                                    "tick_status": outcome["status"], "event_id": event_id,
                                    "business_completion_claim": False}
                    else:
                        raise ValueError("ceo_operation_invalid")
        return response, 200
    except Exception as exc:
        if write_attempted:
            return {"success": False, "status": "ceo_" + operation + "_uncertain",
                "lease": candidate or lease, "binding_id": binding_id,
                "reconciliation_required": True, "retry_permitted": False,
                "error_type": type(exc).__name__}, 503
        return {"success": False, "status": "ceo_store_unavailable",
                "error_type": type(exc).__name__}, 503


def claim_ceo_tick(binding_id=None, runtime_identity=None, *, database_url=None, connect_factory=None):
    """Claim coordination ownership only; caller cannot select policy, TTL or SQL."""
    if not _ceo_identifier(binding_id) or not _ceo_identity(runtime_identity):
        return {"success": False, "status": "ceo_identity_required"}, 400
    return _ceo_store_operation("claim", binding_id, identity=runtime_identity,
                               database_url=database_url, connect_factory=connect_factory)


def heartbeat_ceo_tick(lease=None, *, database_url=None, connect_factory=None):
    if not _ceo_lease(lease):
        return {"success": False, "status": "ceo_lease_required"}, 400
    return _ceo_store_operation("heartbeat", lease["binding_id"], lease=lease,
        identity={key: lease[key] for key in _CEO_IDENTITY_KEYS},
        database_url=database_url, connect_factory=connect_factory)


def finish_ceo_tick(lease=None, outcome=None, *, database_url=None, connect_factory=None):
    if not _ceo_lease(lease) or not _ceo_outcome(outcome):
        return {"success": False, "status": "ceo_lease_and_outcome_required"}, 400
    return _ceo_store_operation("finish", lease["binding_id"], lease=lease, outcome=outcome,
        identity={key: lease[key] for key in _CEO_IDENTITY_KEYS},
        database_url=database_url, connect_factory=connect_factory)


def request_ceo_wake(binding_id=None, *, reason=None, database_url=None, connect_factory=None):
    """Trusted existing canonical-event adapter only, never a public authority API."""
    if not _ceo_identifier(binding_id) or reason not in ("source_changed", "commitment_due", "owner_request", "policy_changed"):
        return {"success": False, "status": "ceo_binding_and_wake_reason_required"}, 400
    return _ceo_store_operation("wake", binding_id, wake_reason=reason,
                               database_url=database_url, connect_factory=connect_factory)


def read_ceo_worker_status(binding_id=None, *, lease=None, database_url=None, connect_factory=None):
    if not _ceo_identifier(binding_id) or (lease is not None and
            (not _ceo_lease(lease) or lease["binding_id"] != binding_id)):
        return {"success": False, "status": "ceo_binding_required"}, 400
    return _ceo_store_operation("status", binding_id, lease=lease,
                               database_url=database_url, connect_factory=connect_factory)


def _ceo_command_guard(cursor, lease):
    if cursor is None or not _ceo_lease(lease):
        raise ValueError("ceo_lease_required")
    if getattr(getattr(cursor, "connection", None), "autocommit", None) is not False:
        raise ValueError("ceo_transaction_required")
    cursor.execute("""select
        extract(epoch from current_setting('statement_timeout')::interval)*1000,
        extract(epoch from current_setting('lock_timeout')::interval)*1000,
        extract(epoch from current_setting('idle_in_transaction_session_timeout')::interval)*1000""")
    bounds = cursor.fetchone()
    try:
        valid_bounds = (isinstance(bounds, (tuple, list)) and len(bounds) == 3
            and all(type(value) is not bool and 0 < float(value) <= cap
                    for value, cap in zip(bounds, (3000, 1000, 10000))))
    except (TypeError, ValueError, OverflowError):
        valid_bounds = False
    if not valid_bounds:
        raise ValueError("ceo_effective_bounds_required")
    cursor.execute("""
        select row_to_json(s), json_build_object(
            'policy_id',p.policy_id,'capability',p.capability,'scope_json',p.scope_json,
            'authority_tier',p.authority_tier,'enabled',p.enabled,'expires_at',p.expires_at,
            'max_actions',p.max_actions,'max_cost',p.max_cost,'rollback_required',p.rollback_required,
            'deterministic_gate_required',p.deterministic_gate_required), b.status
        from app_private.charlie_executive_worker_state s
        join public.charlie_owner_bindings b on b.binding_id = s.binding_id
        join public.charlie_delegation_policies p on p.policy_id = s.policy_id
        where s.binding_id = %(binding_id)s and s.worker_key = 'charlie-ceo-v1'
        for update of s, p, b
    """, {"binding_id": lease["binding_id"]})
    row = cursor.fetchone()
    if not row:
        raise ValueError("ceo_worker_not_configured")
    state, policy, owner_status = row
    cursor.execute("select clock_timestamp()")
    db_now = _ceo_time(cursor.fetchone()[0])
    contract = _ceo_policy_contract(state, policy, owner_status, lease["binding_id"],
        {key: lease[key] for key in _CEO_IDENTITY_KEYS}, db_now)
    if (not _ceo_fence_matches(state, lease) or _ceo_time(state["lease_until"]) <= db_now
            or _ceo_time(state["cycle_deadline_at"]) <= db_now):
        raise ValueError("ceo_lease_lost")
    return contract


def _ceo_admin_work(cursor, lease, contract, work_item_id, *, expected_version=None, claim_run_id=None, command_id=None):
    cursor.execute("""
        select work_item_id,binding_id,status,assigned_agent,updated_at,worker_run_id,evidence
        from public.charlie_admin_work_items
        where binding_id=%(binding_id)s and work_item_id=%(work_item_id)s for update
    """, {"binding_id": lease["binding_id"], "work_item_id": work_item_id})
    row = cursor.fetchone()
    if not row or row[0] != work_item_id or row[1] != lease["binding_id"] or row[3] != "charlie-release-auditor":
        raise ValueError("ceo_admin_work_denied")
    if claim_run_id is None:
        updated = row[4].isoformat() if hasattr(row[4], "isoformat") else row[4]
        version = hashlib.sha256(":".join(str(part or "") for part in
            (row[0], updated, row[2], row[5])).encode("utf-8")).hexdigest()[:20].upper()[:12]
        if row[2] not in ("open", "waiting_external", "waiting_owner") or version != expected_version:
            raise ValueError("ceo_admin_work_version_denied")
    elif row[2] != "in_progress" or row[5] != claim_run_id:
        raise ValueError("ceo_admin_run_denied")
    evidence = row[6] if isinstance(row[6], dict) else {}
    if claim_run_id is not None and evidence.get("admin_task_command_id") != command_id:
        raise ValueError("ceo_admin_command_link_denied")
    task = evidence.get("admin_task")
    fields = {"version", "type", "binding_id", "policy_id", "goal_id", "capability", "resource_id", "effect", "arguments"}
    if (not isinstance(task, dict) or set(task) != fields
            or task["version"] != "charlie_admin_task_v1" or task["type"] != "github_pr_scope_read"
            or task["capability"] != "github_pr_scope_read" or task["effect"] != "read_only"
            or task["resource_id"] != _CEO_GITHUB_RESOURCE or task["binding_id"] != lease["binding_id"]
            or task["policy_id"] != contract["policy_id"]
            or not _ceo_identifier(task["goal_id"])):
        raise ValueError("ceo_admin_descriptor_denied")
    args = task["arguments"]
    if (not isinstance(args, dict) or set(args) != {"repository", "pull_request_number"}
            or args["repository"] != "Crewless9086/amadeus-pig-tracking-system"
            or type(args["pull_request_number"]) is not int or not 1 <= args["pull_request_number"] <= 2147483647):
        raise ValueError("ceo_admin_arguments_denied")
    digest = hashlib.sha256(json.dumps(task, sort_keys=True, separators=(",", ":"),
                                      ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()
    if evidence.get("admin_task_sha256") != digest:
        raise ValueError("ceo_admin_descriptor_digest_denied")
    scope = contract["scope"]
    if (task["capability"] not in scope["allowed_capabilities"]
            or task["resource_id"] not in scope["allowed_resource_ids"]
            or task["goal_id"] not in scope["allowed_goal_ids"]):
        raise ValueError("ceo_admin_scope_denied")
    # Explicit reviewed policy membership establishes this owner's goal scope;
    # a global active status, title or created_by value alone never does.
    cursor.execute("select status from public.charlie_executive_goals where goal_id=%(goal_id)s for update",
                   {"goal_id": task["goal_id"]})
    if cursor.fetchone() != ("active",):
        raise ValueError("ceo_admin_goal_not_current")
    return task, digest


def authorize_and_record_ceo_admin_command(cursor, lease, *, capability=None, resource_id=None,
        work_item_id=None, expected_version=None, idempotency_key=None):
    """Fixed zero-model-cost GET task reservation in the caller's short transaction.

    Caller must hold/update the same AWI row in this transaction, commit before
    GET, dispatch only on allowed AND created, and reconcile unknown commits.
    """
    import re
    if (cursor is None or not _ceo_lease(lease) or capability != "github_pr_scope_read"
            or resource_id != _CEO_GITHUB_RESOURCE or not _ceo_identifier(work_item_id)
            or not isinstance(expected_version, str) or not re.fullmatch(r"[0-9A-F]{12}", expected_version)
            or not isinstance(idempotency_key, str) or len(idempotency_key) > 512):
        return {"allowed": False, "status": "ceo_admin_command_fields_required", "created": False}
    command_id = "CMD-" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:20].upper()
    write_attempted = False
    try:
        contract = _ceo_command_guard(cursor, lease)
        task, digest = _ceo_admin_work(cursor, lease, contract, work_item_id, expected_version=expected_version)
        expected_key = f"ceo-admin:{lease['binding_id']}:{work_item_id}:{expected_version}:{digest}"
        if idempotency_key != expected_key:
            raise ValueError("ceo_admin_key_denied")
        run_id = "CLAIM-" + hashlib.sha256(("ceo-admin-run:" + idempotency_key).encode("utf-8")).hexdigest()[:32]
        payload = {"version": "charlie_ceo_admin_command_v1", "binding_id": lease["binding_id"],
            "work_item_id": work_item_id, "expected_version": expected_version,
            "descriptor_sha256": digest, "claim_run_id": run_id, "lease": lease,
            "capability": capability, "resource_id": resource_id, "goal_id": task["goal_id"], "effect": "read_only"}
        cursor.execute("""select command_id,policy_id,status,payload_json from public.charlie_control_commands
            where idempotency_key=%(key)s""", {"key": idempotency_key})
        existing = cursor.fetchone()
        if existing:
            if existing[0] != command_id or existing[1] != contract["policy_id"] or existing[3] != payload:
                raise ValueError("ceo_admin_command_replay_conflict")
            return {"allowed": True, "status": "duplicate_no_dispatch", "command_id": command_id,
                    "created": False, "policy_id": contract["policy_id"], "claim_run_id": run_id}
        cursor.execute("select count(*) from public.charlie_control_commands where policy_id=%(policy_id)s",
                       {"policy_id": contract["policy_id"]})
        used = cursor.fetchone()[0]
        if type(used) is not int or (contract["max_actions"] != 0 and used >= contract["max_actions"]):
            raise ValueError("ceo_admin_action_budget_held")
        # The closed handler is GET-only and invokes no model. Its modeled cost
        # is exactly zero; paid/other actions cannot use this seam.
        write_attempted = True
        cursor.execute("""
            insert into public.charlie_control_commands (
                command_id,idempotency_key,mission_id,goal_id,command_type,
                authority_tier,policy_id,status,payload_json
            ) select %(command_id)s,%(key)s,null,%(goal_id)s,'github_pr_scope_read',
                %(authority_tier)s,%(policy_id)s,'authorized',%(payload)s::jsonb
              from app_private.charlie_executive_worker_state s
              join public.charlie_delegation_policies p on p.policy_id=s.policy_id
              join public.charlie_owner_bindings b on b.binding_id=s.binding_id
             where s.binding_id=%(binding_id)s and s.worker_key='charlie-ceo-v1'
               and s.lease_id=%(lease_id)s::uuid and s.generation=%(generation)s
               and s.owner_instance_id=%(instance_id)s and s.owner_process_nonce=%(process_nonce)s::uuid
               and s.enabled and b.status='active' and p.enabled
               and s.cycle_deadline_at > clock_timestamp() and s.lease_until > clock_timestamp()
               and (p.expires_at is null or p.expires_at > clock_timestamp())
            on conflict (idempotency_key) do nothing returning command_id
        """, {"command_id": command_id, "key": idempotency_key, "goal_id": task["goal_id"],
               "authority_tier": contract["authority_tier"], "policy_id": contract["policy_id"], "payload": json.dumps(payload), **lease})
        if not cursor.fetchone():
            raise ValueError("ceo_admin_reservation_uncertain")
        return {"allowed": True, "status": "authorized_read_only", "command_id": command_id,
                "created": True, "policy_id": contract["policy_id"], "claim_run_id": run_id,
                "model_cost": "0", "required_gate": "fixed_get_only_handler_current_fence_and_result_recheck"}
    except Exception as exc:
        return {"allowed": False, "status": "ceo_admin_command_uncertain" if write_attempted else
                (str(exc) if isinstance(exc, ValueError) else "ceo_admin_command_unavailable"),
                "command_id": command_id, "created": False, "reconciliation_required": write_attempted,
                "retry_permitted": False, "error_type": type(exc).__name__}


def verify_ceo_admin_command(cursor, lease, command_id):
    import re
    if (cursor is None or not _ceo_lease(lease) or not isinstance(command_id, str)
            or not re.fullmatch(r"CMD-[0-9A-F]{20}", command_id)):
        return {"allowed": False, "status": "ceo_admin_command_fields_required"}
    try:
        contract = _ceo_command_guard(cursor, lease)
        cursor.execute("""select policy_id,status,payload_json from public.charlie_control_commands
            where command_id=%(command_id)s for update""", {"command_id": command_id})
        row = cursor.fetchone()
        if not row or row[0] != contract["policy_id"] or row[1] != "authorized":
            raise ValueError("ceo_admin_command_not_current")
        payload = row[2]
        fields = {"version", "binding_id", "work_item_id", "expected_version", "descriptor_sha256",
                  "claim_run_id", "lease", "capability", "resource_id", "goal_id", "effect"}
        if (not isinstance(payload, dict) or set(payload) != fields
                or payload["version"] != "charlie_ceo_admin_command_v1" or payload["lease"] != lease
                or payload["binding_id"] != lease["binding_id"] or payload["effect"] != "read_only"
                or payload["capability"] != "github_pr_scope_read" or payload["resource_id"] != _CEO_GITHUB_RESOURCE
                or not _ceo_identifier(payload["work_item_id"]) or not _ceo_identifier(payload["goal_id"])):
            raise ValueError("ceo_admin_command_scope_denied")
        task, digest = _ceo_admin_work(cursor, lease, contract, payload["work_item_id"],
                                     claim_run_id=payload["claim_run_id"], command_id=command_id)
        key = f"ceo-admin:{lease['binding_id']}:{payload['work_item_id']}:{payload['expected_version']}:{digest}"
        expected_run = "CLAIM-" + hashlib.sha256(("ceo-admin-run:" + key).encode("utf-8")).hexdigest()[:32]
        if (digest != payload["descriptor_sha256"] or task["goal_id"] != payload["goal_id"]
                or command_id != "CMD-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20].upper()
                or payload["claim_run_id"] != expected_run):
            raise ValueError("ceo_admin_command_changed")
        _ceo_command_guard(cursor, lease)
        return {"allowed": True, "status": "ceo_admin_command_current", "command_id": command_id,
                "policy_id": contract["policy_id"], "claim_run_id": expected_run}
    except Exception as exc:
        return {"allowed": False, "status": str(exc) if isinstance(exc, ValueError) else "ceo_admin_command_unavailable",
                "command_id": command_id, "error_type": type(exc).__name__}


_CEO_PRIVATE_CAPABILITIES = frozenset(('read_email_admin', 'read_admin_work_items', 'read_admin_work_item', 'read_mission', 'read_order', 'read_pig', 'read_sam_conversation', 'read_core_status', 'read_queue', 'read_blocked', 'read_workforce', 'read_analyst', 'read_decisions', 'read_trust', 'read_business_status', 'read_sam_status', 'read_beacon_status', 'read_orders_status', 'read_farm_status', 'private_ceo_notify'))


def _ceo_private_read_key(lease, capability, resource_id, goal_id, subject_sha256):
    context = {"binding_id": lease["binding_id"], "capability": capability,
        "resource_id": resource_id, "goal_id": goal_id, "subject_sha256": subject_sha256}
    return "ceo-private:" + hashlib.sha256(json.dumps(context, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def _ceo_private_context(cursor, lease, contract, capability, resource_id, goal_id):
    if capability not in _CEO_PRIVATE_CAPABILITIES or not _ceo_identifier(goal_id):
        raise ValueError("ceo_private_capability_denied")
    if capability == "private_ceo_notify":
        cursor.execute("""select telegram_chat_id from public.charlie_owner_bindings
            where binding_id=%(binding_id)s and status='active' and channel='telegram' for update""",
            {"binding_id": lease["binding_id"]})
        row = cursor.fetchone()
        import re
        chat = str(row[0]) if row else ""
        if not re.fullmatch(r"-?[1-9][0-9]{0,19}", chat):
            raise ValueError("ceo_private_channel_denied")
        expected = "telegram_private:" + chat
    elif _ceo_read_resource_matches(capability, resource_id, lease["binding_id"]):
        expected = resource_id
    else:
        raise ValueError("ceo_private_scope_denied")
    scope = contract["scope"]
    if (resource_id != expected or capability not in scope["allowed_capabilities"]
            or resource_id not in scope["allowed_resource_ids"] or goal_id not in scope["allowed_goal_ids"]):
        raise ValueError("ceo_private_scope_denied")
    cursor.execute("select status from public.charlie_executive_goals where goal_id=%(goal_id)s for update", {"goal_id": goal_id})
    if cursor.fetchone() != ("active",):
        raise ValueError("ceo_private_goal_not_current")


def authorize_and_record_ceo_private_read(cursor, lease, *, capability=None, resource_id=None,
        goal_id=None, idempotency_key=None, subject_sha256=None):
    """Reserve a CLOSED zero-model direct-read/deterministic-notification path.

    No grounded synthesis, provider/model request or arbitrary tool may use this
    command. Caller commits before expensive work and verifies before final save.
    """
    import re
    if (cursor is None or not _ceo_lease(lease) or not isinstance(capability, str) or capability not in _CEO_PRIVATE_CAPABILITIES
            or not _ceo_identifier(resource_id) or not _ceo_identifier(goal_id)
            or not isinstance(subject_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", subject_sha256)
            or not isinstance(idempotency_key, str) or len(idempotency_key)>128):
        return {"allowed": False, "status": "ceo_private_fields_required", "created": False}
    command_id = "CMD-" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:20].upper()
    attempted = False
    try:
        contract = _ceo_command_guard(cursor, lease)
        _ceo_private_context(cursor, lease, contract, capability, resource_id, goal_id)
        if idempotency_key != _ceo_private_read_key(lease, capability, resource_id, goal_id, subject_sha256):
            raise ValueError("ceo_private_key_denied")
        context = {"capability": capability, "resource_id": resource_id, "goal_id": goal_id,
                   "subject_sha256": subject_sha256, "model_cost": "0", "model_calls_forbidden": True}
        payload = {"version": "charlie_ceo_private_read_v1", "binding_id": lease["binding_id"],
                   "lease": lease, **context}
        cursor.execute("""select command_id,policy_id,status,payload_json from public.charlie_control_commands
            where idempotency_key=%(key)s""", {"key": idempotency_key})
        existing = cursor.fetchone()
        if existing:
            previous = existing[3]
            if (existing[0] != command_id or existing[1] != contract["policy_id"]
                    or not isinstance(previous, dict) or set(previous) != set(payload)
                    or any(previous.get(k) != v for k, v in payload.items() if k != "lease")):
                raise ValueError("ceo_private_replay_conflict")
            return {"allowed": True, "status": "duplicate_no_dispatch", "created": False,
                    "command_id": command_id, "policy_id": contract["policy_id"], **context}
        cursor.execute("select count(*) from public.charlie_control_commands where policy_id=%(policy_id)s",
                       {"policy_id": contract["policy_id"]})
        used = cursor.fetchone()[0]
        if type(used) is not int or (contract["max_actions"] and used >= contract["max_actions"]):
            raise ValueError("ceo_private_action_budget_held")
        attempted = True
        cursor.execute("""
            insert into public.charlie_control_commands
                (command_id,idempotency_key,mission_id,goal_id,command_type,authority_tier,policy_id,status,payload_json)
            select %(command_id)s,%(key)s,null,%(goal_id)s,%(capability)s,%(tier)s,%(policy_id)s,'authorized',%(payload)s::jsonb
            from app_private.charlie_executive_worker_state s
            join public.charlie_delegation_policies p on p.policy_id=s.policy_id
            join public.charlie_owner_bindings b on b.binding_id=s.binding_id
            where s.binding_id=%(binding_id)s and s.worker_key='charlie-ceo-v1'
              and s.lease_id=%(lease_id)s::uuid and s.generation=%(generation)s
              and s.owner_instance_id=%(instance_id)s and s.owner_process_nonce=%(process_nonce)s::uuid
              and s.enabled and b.status='active' and p.enabled
              and s.cycle_deadline_at>clock_timestamp() and s.lease_until>clock_timestamp()
              and (p.expires_at is null or p.expires_at>clock_timestamp())
            on conflict(idempotency_key) do nothing returning command_id
        """, {**lease, "command_id": command_id, "key": idempotency_key, "goal_id": goal_id,
               "capability": capability, "tier": contract["authority_tier"], "policy_id": contract["policy_id"],
               "payload": json.dumps(payload)})
        if not cursor.fetchone():
            raise ValueError("ceo_private_reservation_unproven")
        return {"allowed": True, "status": "ceo_private_read_authorized", "created": True,
                "command_id": command_id, "policy_id": contract["policy_id"], **context}
    except Exception as exc:
        return {"allowed": False, "status": "ceo_private_command_uncertain" if attempted else
            (str(exc) if isinstance(exc, ValueError) else "ceo_private_command_unavailable"),
            "command_id": command_id, "created": False, "reconciliation_required": attempted,
            "retry_permitted": False, "error_type": type(exc).__name__}


def verify_ceo_private_read(cursor, lease, command_id, *, expected_capability=None,
        expected_resource_id=None, expected_subject_sha256=None):
    import re
    if (cursor is None or not _ceo_lease(lease) or not isinstance(command_id, str)
            or not re.fullmatch(r"CMD-[0-9A-F]{20}", command_id)):
        return {"allowed": False, "status": "ceo_private_fields_required"}
    try:
        contract = _ceo_command_guard(cursor, lease)
        cursor.execute("""select policy_id,status,payload_json from public.charlie_control_commands
            where command_id=%(command_id)s for update""", {"command_id": command_id})
        row = cursor.fetchone()
        if not row or row[0] != contract["policy_id"] or row[1] not in ("authorized", "running"):
            raise ValueError("ceo_private_command_not_current")
        p = row[2]
        fields = {"version", "binding_id", "lease", "capability", "resource_id", "goal_id",
                  "subject_sha256", "model_cost", "model_calls_forbidden"}
        if (not isinstance(p, dict) or set(p) != fields or p["version"] != "charlie_ceo_private_read_v1"
                or p["binding_id"] != lease["binding_id"] or not _ceo_lease(p["lease"])
                or p["model_cost"] != "0" or p["model_calls_forbidden"] is not True
                or not isinstance(p["subject_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", p["subject_sha256"])):
            raise ValueError("ceo_private_command_scope_denied")
        if p["capability"] == "private_ceo_notify":
            old = p["lease"]
            if (any(old[key] != lease[key] for key in ("binding_id", "service_id", "source_revision", "policy_scope_sha256"))
                    or old["generation"] > lease["generation"]
                    or (old["generation"] == lease["generation"] and old != lease)):
                raise ValueError("ceo_private_notification_source_changed")
        elif p["lease"] != lease:
            raise ValueError("ceo_private_read_old_lease_denied")
        filters = ((expected_capability, p["capability"]), (expected_resource_id, p["resource_id"]),
                   (expected_subject_sha256, p["subject_sha256"]))
        if p["capability"] == "private_ceo_notify" and any(a is None for a, _ in filters):
            raise ValueError("ceo_private_notification_filters_required")
        if any(a is not None and a != b for a, b in filters):
            raise ValueError("ceo_private_expected_context_denied")
        _ceo_private_context(cursor, lease, contract, p["capability"], p["resource_id"], p["goal_id"])
        cursor.execute("select count(*) from public.charlie_control_commands where policy_id=%(policy_id)s",
                       {"policy_id": contract["policy_id"]})
        used = cursor.fetchone()[0]
        if type(used) is not int or (contract["max_actions"] and used > contract["max_actions"]):
            raise ValueError("ceo_private_action_budget_held")
        key = _ceo_private_read_key(lease, p["capability"], p["resource_id"], p["goal_id"], p["subject_sha256"])
        if command_id != "CMD-" + hashlib.sha256(key.encode()).hexdigest()[:20].upper():
            raise ValueError("ceo_private_command_changed")
        _ceo_command_guard(cursor, lease)
        return {"allowed": True, "status": "ceo_private_read_current", "command_id": command_id,
            "policy_id": contract["policy_id"], **{key: p[key] for key in
                ("capability", "resource_id", "goal_id", "subject_sha256", "model_cost", "model_calls_forbidden")}}
    except Exception as exc:
        return {"allowed": False, "status": str(exc) if isinstance(exc, ValueError) else "ceo_private_command_unavailable",
                "command_id": command_id, "error_type": type(exc).__name__}


def prepare_ceo_admin_task_descriptor(binding_id=None, source_message_id=None, *, capability=None,
        resource_id=None, arguments=None, database_url=None, connect_factory=None):
    import re
    if (not _ceo_identifier(binding_id) or not isinstance(source_message_id, str)
            or not re.fullmatch(r"MSG-[0-9A-F]{20}", source_message_id)
            or capability != "github_pr_scope_read" or resource_id != _CEO_GITHUB_RESOURCE
            or not isinstance(arguments, dict) or set(arguments) != {"repository", "pull_request_number"}
            or arguments["repository"] != "Crewless9086/amadeus-pig-tracking-system"
            or type(arguments["pull_request_number"]) is not int
            or not 1 <= arguments["pull_request_number"] <= 2147483647):
        return {"allowed": False, "status": "ceo_descriptor_fields_required"}
    try:
        with _ceo_bounded_connection(database_url, connect_factory, read_only=True, repeatable_read=True) as connection:
            if connection.autocommit is not False:
                raise ValueError("ceo_transaction_required")
            with connection.cursor() as cursor:
                cursor.execute("""select m.message_id from public.charlie_conversation_messages m
                    join public.charlie_conversation_threads t on t.thread_id=m.thread_id
                    join public.charlie_owner_bindings b on b.binding_id=t.binding_id
                    where m.message_id=%(source)s and t.binding_id=%(binding_id)s
                      and m.role='owner' and b.status='active'""",
                    {"source": source_message_id, "binding_id": binding_id})
                if cursor.fetchone() != (source_message_id,):
                    raise ValueError("ceo_descriptor_owner_source_denied")
                cursor.execute("""select row_to_json(s), json_build_object(
                    'policy_id',p.policy_id,'capability',p.capability,'scope_json',p.scope_json,
                    'authority_tier',p.authority_tier,'enabled',p.enabled,'expires_at',p.expires_at,
                    'max_actions',p.max_actions,'max_cost',p.max_cost,'rollback_required',p.rollback_required,
                    'deterministic_gate_required',p.deterministic_gate_required), b.status
                    from app_private.charlie_executive_worker_state s
                    join public.charlie_owner_bindings b on b.binding_id=s.binding_id
                    join public.charlie_delegation_policies p on p.policy_id=s.policy_id
                    where s.binding_id=%(binding_id)s and s.worker_key='charlie-ceo-v1'""", {"binding_id": binding_id})
                row = cursor.fetchone()
                if not row:
                    raise ValueError("ceo_descriptor_policy_unavailable")
                cursor.execute("select clock_timestamp()")
                contract = _ceo_policy_contract(row[0], row[1], row[2], binding_id, None, _ceo_time(cursor.fetchone()[0]))
                scope = contract["scope"]
                if capability not in scope["allowed_capabilities"] or resource_id not in scope["allowed_resource_ids"]:
                    raise ValueError("ceo_descriptor_scope_denied")
                cursor.execute("""select goal_id from public.charlie_executive_goals
                    where goal_id=any(%(goal_ids)s::text[]) and status='active' order by goal_id limit 2""",
                    {"goal_ids": scope["allowed_goal_ids"]})
                goals = cursor.fetchall()
                if len(goals) != 1:
                    raise ValueError("ceo_descriptor_goal_selection_required")
                task = {"version": "charlie_admin_task_v1", "type": capability, "binding_id": binding_id,
                    "policy_id": contract["policy_id"], "goal_id": goals[0][0], "capability": capability,
                    "resource_id": resource_id, "effect": "read_only", "arguments": dict(arguments)}
            connection.rollback()
        return {"allowed": True, "status": "ceo_admin_descriptor_prepared", "task_descriptor": task}
    except Exception as exc:
        return {"allowed": False, "status": str(exc) if isinstance(exc, ValueError) else "ceo_descriptor_unavailable",
                "error_type": type(exc).__name__}


def verify_ceo_admin_reconciliation(cursor, current_lease, old_command_id):
    """Saved-state observation/HOLD only, never dispatch or result promotion."""
    import math
    import re
    if (cursor is None or not _ceo_lease(current_lease) or not isinstance(old_command_id, str)
            or not re.fullmatch(r"CMD-[0-9A-F]{20}", old_command_id)):
        return {"allowed": False, "status": "ceo_admin_reconciliation_fields_required"}
    try:
        contract = _ceo_command_guard(cursor, current_lease)
        cursor.execute("""select policy_id,status,payload_json,result_json from public.charlie_control_commands
            where command_id=%(command_id)s for update""", {"command_id": old_command_id})
        command = cursor.fetchone()
        if not command or command[0] != contract["policy_id"]:
            raise ValueError("ceo_admin_old_command_denied")
        p = command[2]
        fields = {"version", "binding_id", "work_item_id", "expected_version", "descriptor_sha256",
                  "claim_run_id", "lease", "capability", "resource_id", "goal_id", "effect"}
        if (not isinstance(p, dict) or set(p) != fields or p["version"] != "charlie_ceo_admin_command_v1"
                or not _ceo_lease(p["lease"]) or p["binding_id"] != current_lease["binding_id"]
                or p["lease"]["binding_id"] != current_lease["binding_id"] or p["effect"] != "read_only"
                or p["capability"] != "github_pr_scope_read" or p["resource_id"] != _CEO_GITHUB_RESOURCE
                or not _ceo_identifier(p["work_item_id"]) or not _ceo_identifier(p["goal_id"])
                or not isinstance(p["expected_version"],str) or not re.fullmatch(r"[0-9A-F]{12}",p["expected_version"])
                or not isinstance(p["descriptor_sha256"],str) or not re.fullmatch(r"[0-9a-f]{64}",p["descriptor_sha256"])):
            raise ValueError("ceo_admin_old_command_scope_denied")
        cursor.execute("""select work_item_id,binding_id,status,assigned_agent,updated_at,worker_run_id,evidence,worker_result
            from public.charlie_admin_work_items where binding_id=%(binding_id)s and work_item_id=%(work_item_id)s for update""",
            {"binding_id": current_lease["binding_id"], "work_item_id": p["work_item_id"]})
        row = cursor.fetchone()
        if (not row or row[0] != p["work_item_id"] or row[1] != current_lease["binding_id"]
                or row[3] != "charlie-release-auditor" or row[5] != p["claim_run_id"]
                or not isinstance(row[6], dict)):
            raise ValueError("ceo_admin_old_run_denied")
        evidence = row[6]; task = evidence.get("admin_task")
        if not isinstance(task, dict):
            raise ValueError("ceo_admin_old_descriptor_denied")
        digest = hashlib.sha256(json.dumps(task, sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
        task_fields = {"version","type","binding_id","policy_id","goal_id","capability","resource_id","effect","arguments"}
        args = task.get("arguments")
        if (set(task)!=task_fields or task["version"]!="charlie_admin_task_v1" or task["type"]!="github_pr_scope_read"
                or any(task.get(k)!=p[k] for k in ("binding_id","goal_id","capability","resource_id","effect"))
                or task["policy_id"]!=contract["policy_id"] or not isinstance(args,dict)
                or set(args)!={"repository","pull_request_number"}
                or args["repository"]!="Crewless9086/amadeus-pig-tracking-system"
                or type(args["pull_request_number"]) is not int or not 1<=args["pull_request_number"]<=2147483647
                or digest!=p["descriptor_sha256"] or digest!=evidence.get("admin_task_sha256")
                or evidence.get("admin_task_command_id")!=old_command_id):
            raise ValueError("ceo_admin_old_descriptor_denied")
        scope=contract["scope"]
        if (p["capability"] not in scope["allowed_capabilities"] or p["resource_id"] not in scope["allowed_resource_ids"]
                or p["goal_id"] not in scope["allowed_goal_ids"]):
            raise ValueError("ceo_admin_old_scope_denied")
        key=f"ceo-admin:{p['binding_id']}:{p['work_item_id']}:{p['expected_version']}:{digest}"
        if (old_command_id!="CMD-"+hashlib.sha256(key.encode()).hexdigest()[:20].upper()
                or p["claim_run_id"]!="CLAIM-"+hashlib.sha256(("ceo-admin-run:"+key).encode()).hexdigest()[:32]):
            raise ValueError("ceo_admin_old_command_changed")
        disposition=None; event_id=None
        result=row[7] if isinstance(row[7],dict) else {}
        if command[1]=="succeeded" and row[2]=="done":
            agent=result.get("agent") if isinstance(result.get("agent"),dict) else {}
            confidence=result.get("confidence")
            if (command[3]!={"status":"read_completed","work_item_id":p["work_item_id"]}
                    or evidence.get("read_completed") is not True or evidence.get("business_completed") is not False
                    or evidence.get("delivery_confirmed") is not False or evidence.get("write_authority") is not False
                    or evidence.get("command_id")!=old_command_id or result.get("success") is not True
                    or result.get("read_completed") is not True or result.get("capability")!="github_pr_scope_read"
                    or result.get("review_target")!=args or result.get("write_authority") is not False
                    or result.get("release_gate_passed") is True or agent.get("agent_id")!="charlie-release-auditor"
                    or agent.get("evidence_sufficient") is not True or not agent.get("run_id")
                    or type(confidence) not in (int,float) or not math.isfinite(confidence) or confidence<.96
                    or not result.get("sources") or not result.get("freshness")):
                raise ValueError("ceo_admin_saved_read_unproven")
            disposition="already_recorded_read_only"
        else:
            old=p["lease"]
            if old["generation"]>=current_lease["generation"]:
                raise ValueError("ceo_admin_interruption_not_conclusive")
            interrupted=f"charlie-ceo:{old['binding_id']}:{old['generation']}:{old['lease_id']}:interrupted"
            cursor.execute("select row_to_json(e) from public.operational_events e where idempotency_key=%(key)s",{"key":interrupted})
            erow=cursor.fetchone(); e=erow[0] if erow else None
            if (not isinstance(e,dict) or e.get("event_type")!="charlie_ceo_tick_interrupted"
                    or e.get("domain")!="missions" or e.get("aggregate_type")!="charlie_executive_worker"
                    or e.get("aggregate_id")!=old["binding_id"] or e.get("source_system")!="charlie_ceo_worker"
                    or e.get("source_record_id")!=old["lease_id"] or e.get("correlation_id")!=old["lease_id"]
                    or e.get("authority_tier")!="observe" or e.get("privacy_class")!="owner_private"
                    or e.get("actor_type")!="worker" or e.get("actor_id")!=old["instance_id"]+":"+old["process_nonce"]
                    or e.get("payload_json")!={"generation":old["generation"],"lease_id":old["lease_id"],"status":"expired","error_code":"lease_expired","counts":{}}
                    or e.get("provenance_json")!={"source_ref":"app_private.charlie_executive_worker_state:"+old["binding_id"]}
                    or e.get("idempotency_key")!=interrupted or not isinstance(e.get("event_id"),str)
                    or not re.fullmatch(r"EVT-[0-9A-F]{24}",e["event_id"])):
                raise ValueError("ceo_admin_interruption_not_conclusive")
            event_id=e["event_id"]
            marker={"version":"charlie_admin_recovery_v1","state":"outcome_unknown","command_id":old_command_id,
                "claim_run_id":p["claim_run_id"],"task_sha256":digest,"interrupted_event_id":event_id}
            if command[1] in ("authorized","running") and row[2]=="in_progress" and command[3] in (None,{}):
                disposition="hold_outcome_unknown_only"
            elif command[1]=="blocked" and row[2]=="waiting_external" and evidence.get("admin_task_recovery")==marker:
                disposition="held_outcome_unknown"
            else:
                raise ValueError("ceo_admin_reconciliation_not_eligible")
        _ceo_command_guard(cursor,current_lease)
        return {"allowed":True,"status":"ceo_admin_reconciliation_verified","disposition":disposition,
            "command_id":old_command_id,"claim_run_id":p["claim_run_id"],"work_item_id":p["work_item_id"],
            "interrupted_event_id":event_id,"task_sha256":digest,"dispatch_allowed":False,"business_completion_claim":False}
    except Exception as exc:
        return {"allowed":False,"status":str(exc) if isinstance(exc,ValueError) else "ceo_admin_reconciliation_unavailable",
            "command_id":old_command_id,"error_type":type(exc).__name__}


@contextmanager
def _ceo_bounded_connection(database_url=None, connect_factory=None, *, read_only=False, repeatable_read=False):
    """The existing canonical strict-TLS/bootstrap utility, exposed as a connection."""
    if type(read_only) is not bool or type(repeatable_read) is not bool:
        raise ValueError("ceo_context_flags_required")
    from modules.charlie.email_store import transaction
    with transaction(database_url=database_url, connect_factory=connect_factory,
                     read_only=read_only, repeatable_read=repeatable_read) as cursor:
        yield cursor.connection



_PRIVATE_CEO_EVENTS = frozenset(("private_ceo_follow_up", "private_ceo_brief", "private_ceo_weekly_review"))



_PRIVATE_CEO_ERROR_CODES = frozenset(("", "provider_rejected", "delivery_uncertain", "delivery_receipt_invalid",
    "delivery_receipt_mismatch", "private_telegram_not_ready", "private_telegram_rejected", "private_telegram_send_failed"))



def _private_outbox_time_known(value):
    try:
        _ceo_time(value)
        return True
    except (ValueError,TypeError,OverflowError):
        return False



def _private_ceo_payload(payload,event,binding_id,thread_id,chat_id,*,require_command=True):
    import re
    required={"version","binding_id","thread_id","chat_id","private_text"}
    optional={"command_id","follow_up_id","brief_slot","cadence"}
    if (event not in _PRIVATE_CEO_EVENTS or not isinstance(payload,dict)
            or not required<=set(payload) or not set(payload)<=required|optional
            or payload.get("version")!="charlie_private_ceo_outbox_v1"
            or payload.get("binding_id")!=binding_id or payload.get("thread_id")!=thread_id
            or (require_command and "command_id" not in payload)
            or ("command_id" in payload and not _ceo_identifier(payload["command_id"]))
            or not _ceo_identifier(thread_id) or not isinstance(chat_id,str)
            or not re.fullmatch(r"-?[0-9]{1,24}",chat_id) or payload.get("chat_id")!=chat_id
            or not isinstance(payload.get("private_text"),str) or not payload["private_text"].strip()
            or len(payload["private_text"])>3900):
        raise ValueError("private_ceo_payload_denied")
    if event=="private_ceo_follow_up":
        if (not _ceo_identifier(payload.get("follow_up_id")) or "brief_slot" in payload
                or payload.get("cadence","once")!="once"):
            raise ValueError("private_ceo_followup_denied")
    elif "follow_up_id" in payload:
        raise ValueError("private_ceo_brief_denied")
    expected="weekly" if event=="private_ceo_weekly_review" else "daily"
    if event!="private_ceo_follow_up" and payload.get("cadence",expected)!=expected:
        raise ValueError("private_ceo_cadence_denied")
    if "brief_slot" in payload and (not isinstance(payload["brief_slot"],str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/+\-]{0,159}",payload["brief_slot"])):
        raise ValueError("private_ceo_slot_denied")
    return payload



def _private_ceo_receipt(value,chat_id):
    return (isinstance(value,dict) and set(value)=={"telegram_message_id","telegram_chat_id","telegram_date"}
        and type(value["telegram_message_id"]) is int and value["telegram_message_id"]>0
        and isinstance(value["telegram_chat_id"],str) and value["telegram_chat_id"]==chat_id
        and type(value["telegram_date"]) is int and value["telegram_date"]>0)



def _private_ceo_claim_matches(payload,lease,claim_id,attempt,db_now):
    claim=payload.get("delivery_claim") if isinstance(payload,dict) else None
    if (not isinstance(claim,dict) or set(claim)!={"version","claim_id","attempt","claimed_at","lease"}
            or claim.get("version")!="charlie_private_ceo_claim_v1" or not _ceo_uuid(claim_id)
            or claim.get("claim_id")!=claim_id or type(attempt) is not int or attempt<1
            or claim.get("attempt")!=attempt or claim.get("lease")!=lease):
        return False
    try:
        return _ceo_time(claim["claimed_at"])<=db_now
    except (ValueError,TypeError,OverflowError):
        return False



def _private_ceo_current_row(cursor,lease,outbox_id,*,notification=False):
    # Snapshot is not a lock. Fixed order: worker/policy/binding, thread, command, outbox.
    cursor.execute("select event_type,payload_json from public.charlie_notification_outbox where outbox_id=%(id)s", {"id":outbox_id})
    snapshot=cursor.fetchone()
    if not snapshot or snapshot[0] not in _PRIVATE_CEO_EVENTS:
        raise ValueError("private_ceo_owner_row_denied")
    business=_private_ceo_business_from_stored(snapshot[1],snapshot[0])
    if business['binding_id']!=lease['binding_id']:
        raise ValueError("private_ceo_owner_row_denied")
    cursor.execute("""select b.telegram_chat_id,t.thread_id from public.charlie_owner_bindings b
        join public.charlie_conversation_threads t on t.binding_id=b.binding_id and t.status='active'
        where b.binding_id=%(binding)s and b.status='active' and t.thread_id=%(thread)s
        for update of t""", {"binding":lease['binding_id'],"thread":business['thread_id']})
    owner=cursor.fetchone()
    if not owner:
        raise ValueError("private_ceo_owner_row_denied")
    chat=_private_ceo_chat(owner[0])
    _private_ceo_payload(business,snapshot[0],lease['binding_id'],owner[1],chat)
    if notification:
        _private_ceo_checked_notify(cursor,lease,snapshot[0],business,chat)
    cursor.execute("""select o.event_type,o.channel,o.recipient_key,o.status,o.payload_json,o.attempt_count,
        b.telegram_chat_id,t.thread_id,clock_timestamp()
        from public.charlie_notification_outbox o
        join public.charlie_owner_bindings b on b.binding_id=%(binding)s and b.status='active'
        join public.charlie_conversation_threads t on t.binding_id=b.binding_id and t.status='active'
          and t.thread_id=o.payload_json->>'thread_id'
        where o.outbox_id=%(id)s and o.payload_json->>'binding_id'=b.binding_id
        for update of o""", {"id":outbox_id,"binding":lease['binding_id']})
    row=cursor.fetchone()
    if not row or row[0]!=snapshot[0] or row[1]!='telegram' or row[2]!='owner':
        raise ValueError("private_ceo_owner_row_denied")
    current_business=_private_ceo_business_from_stored(row[4],row[0])
    if current_business!=business or _private_ceo_chat(row[6])!=chat or row[7]!=owner[1]:
        raise ValueError("private_ceo_owner_row_changed")
    row=(*row[:6],chat,*row[7:])
    return row,_ceo_time(row[8])



def _private_ceo_claim_item(oid,row):
    claim=row[4]["delivery_claim"]
    return {"outbox_id":oid,"event_type":row[0],"payload":_private_ceo_business_from_stored(row[4],row[0]),"attempt_count":row[5],
        "claim_id":claim["claim_id"],"expected_attempt":row[5],"claimed_at":claim["claimed_at"],
        "canonical_binding_id":claim["lease"]["binding_id"],"canonical_chat_id":row[6],"private_owner_verified":True,
        "ownership_only_no_notification_authority":True,
        "subject_sha256":private_ceo_subject_sha256(row[0],_private_ceo_business_from_stored(row[4],row[0]))}



def claim_private_ceo_outbox(lease,limit=10,*,database_url=None,connect_factory=None):
    """Claim after the parent's typed notification admission; commit before POST."""
    from uuid import uuid4
    if not _ceo_lease(lease):
        return {"success":False,"status":"ceo_lease_required","items":[]},400
    items,blocked=[],[]
    try:
        with _private_ceo_transaction(database_url=database_url,connect_factory=connect_factory) as cursor:
            _ceo_command_guard(cursor,lease)
            cursor.execute("""select o.outbox_id from public.charlie_notification_outbox o
                where o.event_type=any(%(events)s::text[]) and o.status in ('ceo_pending','ceo_failed')
                and o.channel='telegram' and o.recipient_key='owner' and jsonb_typeof(o.payload_json)='object'
                and o.payload_json->>'binding_id'=%(binding)s and o.attempt_count<5
                and (o.next_attempt_at is null or o.next_attempt_at<=clock_timestamp())
                order by o.created_at,o.outbox_id limit %(limit)s""",
                {"events":list(_PRIVATE_CEO_EVENTS),"binding":lease["binding_id"],"limit":max(1,min(int(limit or 10),50))})
            ids=[r[0] for r in cursor.fetchall()]
            for oid in ids:
                _ceo_command_guard(cursor,lease)
                try:
                    row,db_now=_private_ceo_current_row(cursor,lease,oid)
                except ValueError:
                    blocked.append({"outbox_id":oid,"status":"private_ceo_payload_or_owner_denied"})
                    continue
                if row[3] not in ('ceo_pending','ceo_failed') or type(row[5]) is not int or not 0<=row[5]<5:
                    continue
                if row[3]=='ceo_pending' and row[5]==0 and any(k in row[4] for k in ('delivery_claim','delivery_receipt','delivery_outcome')):
                    blocked.append({"outbox_id":oid,"status":"private_ceo_caller_claim_denied"})
                    continue
                claim={"version":"charlie_private_ceo_claim_v1","claim_id":str(uuid4()),
                       "attempt":row[5]+1,"claimed_at":db_now.isoformat(),"lease":dict(lease)}
                payload={**row[4],"delivery_claim":claim}
                cursor.execute("""update public.charlie_notification_outbox
                    set status='sending',attempt_count=attempt_count+1,next_attempt_at=null,
                        payload_json=%(payload)s::jsonb
                    where outbox_id=%(id)s and status=%(old_status)s and attempt_count=%(old_attempt)s
                    and """+_PRIVATE_CEO_WRITE_FENCE+""" returning outbox_id""", {"id":oid,"old_status":row[3],"old_attempt":row[5],"payload":json.dumps(payload),**lease})
                if not cursor.fetchone():
                    raise ValueError("private_ceo_claim_changed")
                claimed=(row[0],row[1],row[2],'sending',payload,row[5]+1,row[6],row[7],row[8])
                items.append(_private_ceo_claim_item(oid,claimed))
    except Exception as exc:
        return {"success":False,"status":"private_ceo_claim_failed","error_type":exc.__class__.__name__,"items":[]},503
    return {"success":True,"status":"private_ceo_claimed","items":items,"blocked":blocked},200



def verify_private_ceo_outbox_claim(lease,outbox_id,*,claim_id,expected_attempt,database_url=None,connect_factory=None):
    """Immediately before each POST. This fence does not replace notification admission."""
    if not _ceo_lease(lease) or not _ceo_identifier(outbox_id):
        return {"allowed":False,"status":"private_ceo_claim_fields_required"},400
    try:
        with _private_ceo_transaction(database_url=database_url,connect_factory=connect_factory) as cursor:
            _ceo_command_guard(cursor,lease)
            row,db_now=_private_ceo_current_row(cursor,lease,outbox_id)
            if (row[3]!='sending' or row[5]!=expected_attempt
                    or not _private_ceo_claim_matches(row[4],lease,claim_id,expected_attempt,db_now)):
                return {"allowed":False,"status":"private_ceo_claim_denied"},409
            item=_private_ceo_claim_item(outbox_id,row)
    except ValueError:
        return {"allowed":False,"status":"private_ceo_fence_or_owner_denied"},409
    except Exception as exc:
        return {"allowed":False,"status":"private_ceo_verify_failed","error_type":exc.__class__.__name__},503
    return {"allowed":True,"status":"private_ceo_current_claim","item":item},200



def complete_private_ceo_outbox(lease,outbox_id,*,claim_id,expected_attempt,sent,error_code="",uncertain=False,delivery_receipt=None,database_url=None,connect_factory=None):
    if (not _ceo_lease(lease) or not _ceo_identifier(outbox_id) or type(sent) is not bool
            or type(uncertain) is not bool or error_code not in _PRIVATE_CEO_ERROR_CODES):
        return {"success":False,"status":"private_ceo_complete_fields_required"},400
    try:
        with _private_ceo_transaction(database_url=database_url,connect_factory=connect_factory) as cursor:
            _ceo_command_guard(cursor,lease)
            row,db_now=_private_ceo_current_row(cursor,lease,outbox_id,notification=True)
            if (row[3]!='sending' or row[5]!=expected_attempt
                    or not _private_ceo_claim_matches(row[4],lease,claim_id,expected_attempt,db_now)):
                return {"success":False,"status":"private_ceo_claim_denied"},409
            receipt_ok=_private_ceo_receipt(delivery_receipt,row[6])
            unknown=uncertain or (sent and not receipt_ok)
            if sent and not receipt_ok:
                error_code='delivery_receipt_invalid'
            if sent and receipt_ok and not uncertain:
                status,code='sent',''
            elif unknown:
                status,code='dead_letter',error_code or 'delivery_uncertain'
            else:
                status='dead_letter' if expected_attempt>=5 else 'ceo_failed'
                code=error_code or 'provider_rejected'
            _private_ceo_record_completion(cursor,lease,outbox_id,row,db_now,claim_id,expected_attempt,
                status,code,unknown,delivery_receipt if status=='sent' else None)
    except (ValueError,NameError):
        return {"success":False,"status":"private_ceo_fence_or_owner_denied","uncertain":True,"automatic_resend_allowed":False},409
    except Exception as exc:
        return {"success":False,"status":"private_ceo_complete_failed","error_type":exc.__class__.__name__,"uncertain":True,"automatic_resend_allowed":False},503
    return {"success":True,"status":status,"uncertain":unknown,"automatic_resend_allowed":status=='ceo_failed'},200



def reconcile_stranded_private_ceo_outbox(lease,limit=50,*,database_url=None,connect_factory=None):
    """No resend; current fence blocks an older sender and holds unknown legacy sends."""
    if not _ceo_lease(lease):
        return {"success":False,"status":"ceo_lease_required","items":[]},400
    items=[]
    try:
        with _private_ceo_transaction(database_url=database_url,connect_factory=connect_factory) as cursor:
            _ceo_command_guard(cursor,lease)
            cursor.execute("""select o.outbox_id,o.event_type,o.payload_json,o.attempt_count,clock_timestamp()
                from public.charlie_notification_outbox o
                join public.charlie_owner_bindings b on b.binding_id=%(binding)s and b.status='active'
                where o.status='sending' and o.channel='telegram' and o.recipient_key='owner'
                  and ((o.event_type in ('private_ceo_follow_up','private_ceo_brief','private_ceo_weekly_review')
                    and o.payload_json->>'binding_id'=b.binding_id and o.payload_json->>'chat_id'=b.telegram_chat_id)
                    or (left(o.event_type,12)<>'private_ceo_'
                      and (o.payload_json->>'binding_id'=b.binding_id or o.payload_json->>'chat_id'=b.telegram_chat_id)))
                order by o.created_at,o.outbox_id limit %(limit)s""",
                {"binding":lease['binding_id'],"limit":max(1,min(int(limit or 50),100))})
            candidates=cursor.fetchall()
            for oid,event,payload,attempt,db_time in candidates:
                payload=payload if isinstance(payload,dict) else {}
                claim=payload.get('delivery_claim') if isinstance(payload.get('delivery_claim'),dict) else {}
                known=_private_outbox_time_known(claim.get('claimed_at'))
                if event not in _PRIVATE_CEO_EVENTS:
                    items.append({"outbox_id":oid,"status":"legacy_sending_unknown_held","claim_time_known":known,"automatic_resend_allowed":False})
                    continue
                if _private_ceo_claim_matches(payload,lease,claim.get('claim_id'),attempt,_ceo_time(db_time)):
                    items.append({"outbox_id":oid,"status":"current_epoch_sending_held","claim_time_known":True,"automatic_resend_allowed":False})
                    continue
                _ceo_command_guard(cursor,lease)
                try:
                    row,db_now=_private_ceo_current_row(cursor,lease,oid,notification=True)
                except (ValueError,NameError):
                    items.append({"outbox_id":oid,"status":"stranded_notification_authority_held","claim_time_known":known,"automatic_resend_allowed":False})
                    continue
                if row[3]!='sending' or row[5]!=attempt or row[4]!=payload:
                    items.append({"outbox_id":oid,"status":"stranded_row_changed_held","automatic_resend_allowed":False})
                    continue
                _private_ceo_record_completion(cursor,lease,oid,row,db_now,claim.get('claim_id'),attempt,
                    'dead_letter','delivery_uncertain',True,None)
                items.append({"outbox_id":oid,"status":"dead_letter","uncertain":True,"claim_time_known":known,"automatic_resend_allowed":False})
    except (ValueError,NameError):
        return {"success":False,"status":"private_ceo_fence_denied","items":[]},409
    except Exception as exc:
        return {"success":False,"status":"private_ceo_reconcile_failed","error_type":exc.__class__.__name__,"items":[]},503
    return {"success":True,"status":"private_ceo_stranded_reviewed","items":items},200



def read_private_ceo_outbox_status(lease,limit=50,*,database_url=None,connect_factory=None):
    if not _ceo_lease(lease):
        return {"success":False,"status":"ceo_lease_required","items":[]},400
    items=[]
    try:
        with _private_ceo_transaction(database_url=database_url,connect_factory=connect_factory) as cursor:
            _ceo_command_guard(cursor,lease)
            cursor.execute("""select o.outbox_id,o.event_type,o.status,o.attempt_count,o.last_error,o.payload_json,b.telegram_chat_id
                from public.charlie_notification_outbox o
                join public.charlie_owner_bindings b on b.binding_id=%(binding)s and b.status='active'
                where o.channel='telegram' and o.recipient_key='owner'
                  and ((o.event_type in ('private_ceo_follow_up','private_ceo_brief','private_ceo_weekly_review')
                    and o.payload_json->>'binding_id'=b.binding_id and o.payload_json->>'chat_id'=b.telegram_chat_id)
                    or (left(o.event_type,12)<>'private_ceo_'
                      and (o.payload_json->>'binding_id'=b.binding_id or o.payload_json->>'chat_id'=b.telegram_chat_id)))
                  and (o.event_type=any(%(events)s::text[]) or o.status='sending')
                order by o.created_at desc,o.outbox_id limit %(limit)s""",
                {"binding":lease["binding_id"],"events":list(_PRIVATE_CEO_EVENTS),"limit":max(1,min(int(limit or 50),100))})
            for oid,event,status,attempt,error,payload,chat in cursor.fetchall():
                payload=payload if isinstance(payload,dict) else {}
                claim=payload.get('delivery_claim') if isinstance(payload.get('delivery_claim'),dict) else {}
                known=_private_outbox_time_known(claim.get('claimed_at'))
                receipt=payload.get('delivery_receipt'); valid=_private_ceo_receipt(receipt,chat)
                items.append({"outbox_id":oid,"event_type":event if event in _PRIVATE_CEO_EVENTS else 'legacy',
                    "status":status,"attempt_count":attempt,"error_code":error if error in _PRIVATE_CEO_ERROR_CODES else 'unrecognized',
                    "claim_time_known":known,"claim_id":claim.get('claim_id') if _ceo_uuid(claim.get('claim_id')) else None,
                    "delivery_state":"sending_unknown_held" if status=='sending' and not known else status,
                    "verified_telegram_receipt":valid,
                    "telegram_message_id":receipt['telegram_message_id'] if valid else None,
                    "telegram_date":receipt['telegram_date'] if valid else None,
                    "automatic_resend_allowed":event in _PRIVATE_CEO_EVENTS and status in ('ceo_pending','ceo_failed')})
    except ValueError:
        return {"success":False,"status":"private_ceo_fence_denied","items":[]},409
    except Exception as exc:
        return {"success":False,"status":"private_ceo_status_failed","error_type":exc.__class__.__name__,"items":[]},503
    return {"success":True,"status":"private_ceo_outbox_status","items":items,
            "unattributed_legacy_rows":"not_claimed_absent"},200



def _private_ceo_business_from_stored(payload,event):
    if not isinstance(payload,dict):
        raise ValueError("private_ceo_payload_denied")
    internal={"delivery_claim","delivery_receipt","delivery_outcome"}
    business={key:value for key,value in payload.items() if key not in internal}
    _private_ceo_payload(business,event,business.get("binding_id"),business.get("thread_id"),business.get("chat_id"))
    return business



def private_ceo_subject_sha256(event_type,payload):
    """Strict business payload only; no operational metadata or implicit dropping."""
    if not isinstance(payload,dict):
        raise ValueError("private_ceo_payload_denied")
    _private_ceo_payload(payload,event_type,payload.get("binding_id"),payload.get("thread_id"),payload.get("chat_id"),require_command=False)
    business={key:value for key,value in payload.items() if key!="command_id"}
    return hashlib.sha256(json.dumps({"event_type":event_type,"payload":business},sort_keys=True,
        separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8")).hexdigest()



def enqueue_private_ceo_outbox(cursor,lease,*,event_type,idempotency_key,payload,notification_command_id):
    """Same caller transaction: typed notify command + queue + lifecycle must commit together.

    This function owns no connection/commit. Caller commits only on allowed; any
    write-time failure propagates for rollback. New verifier is an explicit
    integration dependency, never an optional fallback.
    """
    if (cursor is None or not _ceo_lease(lease) or event_type not in _PRIVATE_CEO_EVENTS
            or not isinstance(idempotency_key,str) or not 1<=len(idempotency_key)<=512
            or not isinstance(payload,dict) or payload.get("command_id")!=notification_command_id
            or not _ceo_identifier(notification_command_id)):
        return {"success":False,"allowed":False,"status":"private_ceo_enqueue_fields_required","created":False}
    write_attempted=False
    try:
        _ceo_command_guard(cursor,lease)
        cursor.execute("""select b.telegram_chat_id,t.thread_id
            from public.charlie_owner_bindings b
            join public.charlie_conversation_threads t on t.binding_id=b.binding_id and t.status='active'
            where b.binding_id=%(binding)s and b.status='active' and t.thread_id=%(thread)s
            for update of b,t""", {"binding":lease["binding_id"],"thread":payload.get("thread_id")})
        current=cursor.fetchone()
        if not current:
            raise ValueError("private_ceo_owner_row_denied")
        current=(_private_ceo_chat(current[0]),current[1])
        _private_ceo_payload(payload,event_type,lease["binding_id"],current[1],current[0])
        subject=private_ceo_subject_sha256(event_type,payload)
        resource="telegram_private:"+current[0]
        checked=verify_ceo_private_read(cursor,lease,notification_command_id,
            expected_capability="private_ceo_notify",expected_resource_id=resource,expected_subject_sha256=subject)
        if (not isinstance(checked,dict) or checked.get("allowed") is not True
                or checked.get("status")!="ceo_private_read_current"
                or checked.get("command_id")!=notification_command_id
                or checked.get("capability")!="private_ceo_notify" or checked.get("resource_id")!=resource
                or checked.get("subject_sha256")!=subject or checked.get("model_cost")!="0"
                or checked.get("model_calls_forbidden") is not True):
            raise ValueError("private_ceo_notify_command_denied")
        oid="OUT-"+hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:20].upper()
        cursor.execute("""select outbox_id,idempotency_key,event_type,channel,recipient_key,status,payload_json
            from public.charlie_notification_outbox
            where idempotency_key=%(key)s or (event_type=any(%(events)s::text[])
              and payload_json->>'command_id'=%(command)s)
            order by outbox_id for update limit 2""",
            {"key":idempotency_key,"events":list(_PRIVATE_CEO_EVENTS),"command":notification_command_id})
        existing=cursor.fetchall()
        if existing:
            if (len(existing)!=1 or existing[0][:5]!=(oid,idempotency_key,event_type,'telegram','owner')
                    or existing[0][5] not in ('ceo_pending','ceo_failed','sending','sent','dead_letter')
                    or _private_ceo_business_from_stored(existing[0][6],event_type)!=payload):
                raise ValueError("private_ceo_enqueue_identity_conflict")
            return {"success":True,"allowed":True,"status":"duplicate","created":False,"outbox_id":oid}
        write_attempted=True
        cursor.execute("""insert into public.charlie_notification_outbox
            (outbox_id,idempotency_key,channel,recipient_key,event_type,payload_json,status)
            select %(id)s,%(key)s,'telegram','owner',%(event)s,%(payload)s::jsonb,'ceo_pending'
            where """+_PRIVATE_CEO_WRITE_FENCE+""" on conflict(idempotency_key) do nothing returning outbox_id""",
            {"id":oid,"key":idempotency_key,"event":event_type,"payload":json.dumps(payload,ensure_ascii=False,allow_nan=False),**lease})
        inserted=cursor.fetchone()
        if not inserted or inserted[0]!=oid:
            raise ValueError("private_ceo_enqueue_commit_identity_unknown")
        return {"success":True,"allowed":True,"status":"created","created":True,"outbox_id":oid}
    except (ValueError,NameError):
        if write_attempted:
            raise
        return {"success":False,"allowed":False,"status":"private_ceo_enqueue_denied","created":False}



def _private_ceo_checked_notify(cursor,lease,event,business,chat_id):
    subject=private_ceo_subject_sha256(event,business)
    resource="telegram_private:"+chat_id
    checked=verify_ceo_private_read(cursor,lease,business["command_id"],
        expected_capability="private_ceo_notify",expected_resource_id=resource,expected_subject_sha256=subject)
    if (not isinstance(checked,dict) or checked.get("allowed") is not True
            or checked.get("status")!="ceo_private_read_current" or checked.get("command_id")!=business["command_id"]
            or checked.get("capability")!="private_ceo_notify" or checked.get("resource_id")!=resource
            or checked.get("subject_sha256")!=subject or checked.get("model_cost")!="0"
            or checked.get("model_calls_forbidden") is not True or not _ceo_identifier(checked.get("policy_id"))):
        raise ValueError("private_ceo_notify_command_denied")
    return checked



def _private_ceo_chat(value):
    import re
    if type(value) not in (str,int) or not re.fullmatch(r"-?[0-9]{1,24}",str(value)):
        raise ValueError("private_ceo_chat_denied")
    return str(value)



def _private_ceo_followup_context(cursor,business,event,outbox_id,status,receipt,db_now):
    if event!='private_ceo_follow_up':
        return None
    cursor.execute("select open_context_json from public.charlie_conversation_threads where thread_id=%(thread)s and binding_id=%(binding)s",
        {"thread":business['thread_id'],"binding":business['binding_id']})
    row=cursor.fetchone()
    if not row or not isinstance(row[0],dict):
        raise ValueError("private_ceo_followup_context_denied")
    current=dict(row[0]); pending=current.get('scheduled_reads_v1')
    if not isinstance(pending,list) or any(not isinstance(item,dict) for item in pending):
        raise ValueError("private_ceo_followup_context_denied")
    pending=[dict(item) for item in pending]
    matches=[item for item in pending if item.get('follow_up_id')==business['follow_up_id']]
    if (len(matches)!=1 or matches[0].get('status')!='queued'
            or matches[0].get('outbox_id')!=outbox_id or matches[0].get('command_id')!=business['command_id']
            or matches[0].get('binding_id')!=business['binding_id']):
        raise ValueError("private_ceo_followup_target_changed")
    if status=='sent':
        matches[0].update(status='delivered',delivered_at=db_now.isoformat(),delivery_receipt=dict(receipt))
    elif status=='dead_letter':
        matches[0].update(status='delivery_uncertain',delivery_uncertain_at=db_now.isoformat())
    else:
        return None
    current['scheduled_reads_v1']=pending
    return current



def _private_ceo_record_completion(cursor,lease,outbox_id,row,db_now,claim_id,attempt,status,code,unknown,receipt):
    business=_private_ceo_business_from_stored(row[4],row[0])
    checked=_private_ceo_checked_notify(cursor,lease,row[0],business,row[6])
    context=_private_ceo_followup_context(cursor,business,row[0],outbox_id,status,receipt,db_now)
    outcome={"status":status,"error_code":code,"observed_at":db_now.isoformat(),
        "claim_id":claim_id,"attempt":attempt,"uncertain":unknown}
    payload={**row[4],"delivery_outcome":outcome}
    if status=='sent':payload['delivery_receipt']=dict(receipt)
    cursor.execute("""update public.charlie_notification_outbox
        set status=%(status)s,last_error=%(error)s,payload_json=%(payload)s::jsonb,
            sent_at=case when %(status)s='sent' then clock_timestamp() else sent_at end,
            next_attempt_at=case when %(status)s='ceo_failed'
                then clock_timestamp()+make_interval(secs=>least(900,30*power(2,attempt_count)::int)) else null end
        where outbox_id=%(id)s and status='sending' and attempt_count=%(attempt)s
          and (payload_json#>>'{delivery_claim,claim_id}') is not distinct from %(claim_id)s
        and """+_PRIVATE_CEO_WRITE_FENCE+""" returning status""", {"id":outbox_id,"status":status,"error":code,"payload":json.dumps(payload,ensure_ascii=False,allow_nan=False),
            "attempt":attempt,"claim_id":claim_id,**lease})
    if not cursor.fetchone():raise ValueError("private_ceo_completion_changed")
    if status in ('sent','dead_letter'):
        result={"version":"charlie_private_ceo_delivery_v1","outbox_id":outbox_id,"status":status,
            "claim_id":claim_id,"attempt":attempt,"uncertain":unknown,
            "receipt_sha256":hashlib.sha256(json.dumps(receipt,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest() if receipt is not None else None}
        result['result_sha256']=hashlib.sha256(json.dumps(result,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
        cursor.execute("""update public.charlie_control_commands
            set status=%(status)s,result_json=%(result)s::jsonb,error_text=%(error)s,
                started_at=coalesce(started_at,clock_timestamp()),completed_at=clock_timestamp(),attempt_count=attempt_count+1
            where command_id=%(command)s and policy_id=%(policy)s and status in ('authorized','running')
            and """+_PRIVATE_CEO_WRITE_FENCE+""" returning command_id""", {"command":business['command_id'],"policy":checked['policy_id'],
                "status":'succeeded' if status=='sent' else 'blocked',"result":json.dumps(result),"error":code,**lease})
        if not cursor.fetchone():raise ValueError("private_ceo_command_completion_changed")
    if context is not None:
        cursor.execute("""update public.charlie_conversation_threads set open_context_json=%(context)s::jsonb,updated_at=clock_timestamp()
            where thread_id=%(thread)s and binding_id=%(binding)s and """+_PRIVATE_CEO_WRITE_FENCE+""" returning thread_id""",
            {"thread":business['thread_id'],"binding":business['binding_id'],"context":json.dumps(context,ensure_ascii=False,allow_nan=False),**lease})
        if not cursor.fetchone():raise ValueError("private_ceo_followup_completion_changed")



def _private_ceo_transaction(*,database_url=None,connect_factory=None):
    """Fixed late forwarding to the existing qualified cursor transaction only."""
    from modules.charlie.email_store import transaction
    return transaction(database_url=database_url,connect_factory=connect_factory,read_only=False)



_PRIVATE_CEO_WRITE_FENCE = """exists (
    select 1 from app_private.charlie_executive_worker_state s
    join public.charlie_delegation_policies p on p.policy_id=s.policy_id
    join public.charlie_owner_bindings b on b.binding_id=s.binding_id
    where s.binding_id=%(binding_id)s and s.worker_key='charlie-ceo-v1'
      and s.lease_id=%(lease_id)s::uuid and s.generation=%(generation)s
      and s.owner_instance_id=%(instance_id)s and s.owner_process_nonce=%(process_nonce)s::uuid
      and s.expected_service_id=%(service_id)s and s.expected_source_revision=%(source_revision)s
      and s.policy_scope_sha256=%(policy_scope_sha256)s
      and s.enabled and p.enabled and b.status='active'
      and clock_timestamp()<s.cycle_deadline_at and clock_timestamp()<s.lease_until
      and (p.expires_at is null or clock_timestamp()<p.expires_at)
)"""



def _private_outbox_known_not_sent(payload,attempt):
    if not isinstance(payload,dict) or type(attempt) is not int or attempt<1:
        return False
    claim=payload.get('delivery_claim');outcome=payload.get('delivery_outcome')
    return (isinstance(claim,dict) and isinstance(outcome,dict)
        and claim.get('version')=='charlie_outbox_claim_v1' and _ceo_uuid(claim.get('claim_id'))
        and type(claim.get('attempt')) is int and claim['attempt']==attempt
        and outcome.get('version')=='charlie_outbox_outcome_v1' and outcome.get('status')=='failed'
        and outcome.get('known_not_sent') is True and outcome.get('uncertain') is False
        and outcome.get('claim_id')==claim['claim_id']
        and type(outcome.get('attempt')) is int and outcome['attempt']==attempt)

# Fixed typed CEO qualification/delegation. Qualification never reserves a command.
_CEO_CORE_CAPABILITY = "core_engineering_task"
_CEO_CORE_REPOSITORY = "Crewless9086/amadeus-pig-tracking-system"
_CEO_CORE_RESOURCE = "core_repository:" + _CEO_CORE_REPOSITORY
_CEO_CORE_VERSION = "charlie_ceo_core_delegation_v1"


def _ceo_read_resource_matches(capability, resource_id, binding_id):
    import re
    exact = {
        "read_email_admin": "gmail_mailbox:charlnieuwendyk@gmail.com",
        "read_admin_work_items": "charlie_owner:" + str(binding_id),
        "read_admin_work_item": "charlie_owner:" + str(binding_id),
        "read_business_status": "business_portfolio:amadeus",
        "read_sam_status": "sam:live_stock", "read_beacon_status": "beacon:workforce",
        "read_orders_status": "orders:portfolio", "read_farm_status": "farm:amadeus",
    }
    core = {"read_core_status", "read_queue", "read_blocked", "read_workforce",
            "read_analyst", "read_decisions", "read_trust"}
    if capability in core:
        return resource_id == _CEO_CORE_RESOURCE
    if capability in exact:
        return resource_id == exact[capability]
    prefixes = {"read_mission": "core_mission:", "read_order": "order:",
                "read_pig": "pig:", "read_sam_conversation": "sam_conversation:"}
    prefix = prefixes.get(capability)
    return bool(prefix and isinstance(resource_id, str) and resource_id.startswith(prefix)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,119}", resource_id[len(prefix):]))


def _ceo_core_arguments(arguments):
    """An exact finite preparation task, never an arbitrary command or grant."""
    from decimal import Decimal, InvalidOperation
    from pathlib import PurePosixPath
    from modules.charlie.delegated_governance import PROTECTED_PATH_MARKERS, PROTECTED_TERMS
    fields = {"repository", "title", "instructions", "acceptance_criteria", "requested_paths", "model_cost_limit"}
    if not isinstance(arguments, dict) or set(arguments) != fields or arguments["repository"] != _CEO_CORE_REPOSITORY:
        raise ValueError("ceo_core_arguments_required")
    if any(not isinstance(arguments[k], str) or not arguments[k].strip() or len(arguments[k]) > cap
           for k, cap in (("title", 160), ("instructions", 2500))):
        raise ValueError("ceo_core_instructions_required")
    if any(arguments[key] != arguments[key].strip() for key in ("title", "instructions")):
        raise ValueError("ceo_core_canonical_text_required")
    for key, cap, length in (("acceptance_criteria", 20, 500), ("requested_paths", 20, 240)):
        values = arguments[key]
        if (not isinstance(values, list) or not 1 <= len(values) <= cap
                or any(not isinstance(v, str) or not v.strip() or len(v) > length for v in values)
                or len(set(values)) != len(values)):
            raise ValueError("ceo_core_finite_scope_required")
    for value in arguments["requested_paths"]:
        path = PurePosixPath(value)
        if ("\\" in value or path.is_absolute() or ":" in value or ".." in path.parts
                or str(path) != value or value in (".", "")
                or any(marker in value.lower() for marker in PROTECTED_PATH_MARKERS)):
            raise ValueError("ceo_core_protected_path_requires_owner")
    text = (arguments["title"] + " " + arguments["instructions"]).lower()
    if any(term in text for term in PROTECTED_TERMS):
        raise ValueError("ceo_core_protected_effect_requires_owner")
    try:
        limit = Decimal(arguments["model_cost_limit"])
        if (not isinstance(arguments["model_cost_limit"], str) or not limit.is_finite()
                or limit < 0 or limit.as_tuple().exponent < -6):
            raise ValueError("ceo_core_model_cost_required")
    except (InvalidOperation, TypeError):
        raise ValueError("ceo_core_model_cost_required") from None
    return json.loads(json.dumps(arguments, ensure_ascii=False, sort_keys=True, allow_nan=False))


def _ceo_source_core_arguments(content):
    """Only a literal retained owner specification, not planner-produced scope."""
    if not isinstance(content, str):
        raise ValueError("ceo_core_exact_owner_spec_required")
    text = content.strip()
    if "```" in text:
        import re
        fences=list(re.finditer(r"```(?:json)?\s*([\s\S]*?)```",text,re.I))
        if len(fences)!=1 or text[fences[0].end():].strip():
            raise ValueError("ceo_core_exact_owner_spec_required")
        prefix=text[:fences[0].start()].strip().lower()
        if prefix and (not re.match(r"^(?:(?:please|asseblief)\s+)?(?:(?:can you|could you|would you|kan jy|sal jy)\s+(?:(?:please|asseblief)\s+)?)?(?:implement|build|create|prepare|run|do|fix|repair|investigate|work|get|maak|bou|herstel|ontwikkel)\b",prefix)
                or re.search(r"\b(not|nie|moenie|cancel|stop|don't)\b|\?",prefix)):
            raise ValueError("ceo_core_affirmative_owner_spec_required")
        text=fences[0].group(1).strip()
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        raise ValueError("ceo_core_exact_owner_spec_required") from None
    if not isinstance(value, dict) or set(value) != {"core_engineering_task"}:
        raise ValueError("ceo_core_exact_owner_spec_required")
    return _ceo_core_arguments(value["core_engineering_task"])


def _ceo_qualification(cursor, binding_id, source_message_id, capability, resource_id, goal_id=None):
    import re
    if (not _ceo_identifier(binding_id) or not isinstance(source_message_id, str)
            or not re.fullmatch(r"MSG-[0-9A-F]{20}", source_message_id)):
        raise ValueError("ceo_qualification_source_required")
    cursor.execute("""select m.message_id,m.content from public.charlie_conversation_messages m
        join public.charlie_conversation_threads t on t.thread_id=m.thread_id
        join public.charlie_owner_bindings b on b.binding_id=t.binding_id
        where m.message_id=%(source)s and t.binding_id=%(binding_id)s
          and m.role='owner' and b.status='active'""",
        {"source": source_message_id, "binding_id": binding_id})
    source = cursor.fetchone()
    if not source or source[0] != source_message_id:
        raise ValueError("ceo_qualification_owner_source_denied")
    cursor.execute("""select row_to_json(s), json_build_object(
        'policy_id',p.policy_id,'capability',p.capability,'scope_json',p.scope_json,
        'authority_tier',p.authority_tier,'enabled',p.enabled,'expires_at',p.expires_at,
        'max_actions',p.max_actions,'max_cost',p.max_cost,'rollback_required',p.rollback_required,
        'deterministic_gate_required',p.deterministic_gate_required), b.status
        from app_private.charlie_executive_worker_state s
        join public.charlie_owner_bindings b on b.binding_id=s.binding_id
        join public.charlie_delegation_policies p on p.policy_id=s.policy_id
        where s.binding_id=%(binding_id)s and s.worker_key='charlie-ceo-v1'""", {"binding_id": binding_id})
    row = cursor.fetchone()
    if not row:
        raise ValueError("ceo_qualification_policy_unavailable")
    cursor.execute("select clock_timestamp()")
    contract = _ceo_policy_contract(row[0], row[1], row[2], binding_id, None, _ceo_time(cursor.fetchone()[0]))
    scope = contract["scope"]
    if capability not in scope["allowed_capabilities"] or resource_id not in scope["allowed_resource_ids"]:
        raise ValueError("ceo_qualification_scope_denied")
    if goal_id is not None and (not _ceo_identifier(goal_id) or goal_id not in scope["allowed_goal_ids"]):
        raise ValueError("ceo_qualification_goal_denied")
    cursor.execute("""select goal_id from public.charlie_executive_goals
        where goal_id=any(%(goal_ids)s::text[]) and status='active' order by goal_id limit 2""",
        {"goal_ids": [goal_id] if goal_id is not None else scope["allowed_goal_ids"]})
    goals = cursor.fetchall()
    if len(goals) != 1 or (goal_id is not None and goals[0][0] != goal_id):
        raise ValueError("ceo_qualification_goal_selection_required")
    return contract, goals[0][0], source[1]


def qualify_ceo_scheduled_read(binding_id, *, capability, resource_id, subject_sha256,
        goal_id=None, source_message_id, database_url=None, connect_factory=None):
    import re
    if (not isinstance(subject_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", subject_sha256)
            or capability not in _CEO_PRIVATE_CAPABILITIES or capability == "private_ceo_notify"
            or not _ceo_read_resource_matches(capability, resource_id, binding_id)):
        return {"allowed": False, "status": "ceo_read_qualification_fields_required"}
    try:
        with _ceo_bounded_connection(database_url, connect_factory, read_only=True, repeatable_read=True) as connection:
            with connection.cursor() as cursor:
                contract, goal, _ = _ceo_qualification(cursor, binding_id, source_message_id, capability, resource_id, goal_id)
        return {"allowed": True, "status": "ceo_read_qualified_no_command", "binding_id": binding_id,
            "goal_id": goal, "policy_id": contract["policy_id"], "scope_hash": contract["scope_sha256"],
            "scope": contract["scope"], "command_reserved": False, "execution_authority": False}
    except Exception as exc:
        return {"allowed": False, "status": str(exc) if isinstance(exc, ValueError) else "ceo_qualification_unavailable",
                "error_type": type(exc).__name__}


def prepare_ceo_core_task_descriptor(binding_id=None, source_message_id=None, *, arguments=None,
        goal_id=None, title=None, instructions=None, database_url=None, connect_factory=None):
    from decimal import Decimal
    try:
        with _ceo_bounded_connection(database_url, connect_factory, read_only=True, repeatable_read=True) as connection:
            with connection.cursor() as cursor:
                contract, goal, content = _ceo_qualification(cursor, binding_id, source_message_id,
                    _CEO_CORE_CAPABILITY, _CEO_CORE_RESOURCE, goal_id)
                if arguments is None:
                    cursor.execute("select title,constraints_json from public.charlie_executive_goals where goal_id=%(goal)s and status='active'",{"goal":goal})
                    row=cursor.fetchone()
                    if not row:raise ValueError("ceo_core_canonical_scope_facts_required")
                    rule=_ceo_core_goal_rule(row[1])
                    proposed={"repository":_CEO_CORE_REPOSITORY,"title":title.strip()[:160] if isinstance(title,str) and title.strip() else str(row[0] or "").strip()[:160],
                        "instructions":instructions.strip() if isinstance(instructions,str) else content.strip() if instructions is None else instructions,
                        "requested_paths":rule.get("allowed_paths"),"acceptance_criteria":rule.get("acceptance_criteria"),
                        "model_cost_limit":rule.get("model_cost_limit")}
                    args=_ceo_core_arguments(proposed)
                else:
                    args=_ceo_core_arguments(arguments)
                _ceo_core_source_qualifies(cursor,binding_id,source_message_id,content,args,goal,contract["scope"])
                if Decimal(args["model_cost_limit"]) > Decimal(contract["max_cost"]):
                    raise ValueError("ceo_core_task_cost_exceeds_policy")
        task = {"version": "charlie_admin_task_v1", "type": _CEO_CORE_CAPABILITY,
            "binding_id": binding_id, "policy_id": contract["policy_id"], "goal_id": goal,
            "capability": _CEO_CORE_CAPABILITY, "resource_id": _CEO_CORE_RESOURCE,
            "effect": "engineering_prepare", "arguments": args}
        return {"allowed": True, "status": "ceo_core_descriptor_qualified_no_command",
            "task_descriptor": task, "scope_hash": contract["scope_sha256"], "execution_authority": False}
    except Exception as exc:
        return {"allowed": False, "status": str(exc) if isinstance(exc, ValueError) else "ceo_core_descriptor_unavailable",
                "error_type": type(exc).__name__}



def _ceo_core_task_locked(cursor, binding_id, work_item_id, *, expected_version=None):
    from modules.charlie.admin_work import validate_admin_task, admin_task_sha256, work_version
    cursor.execute("""select work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,
        created_at,updated_at,worker_result,evidence,worker_run_id,source_message_id
        from public.charlie_admin_work_items where binding_id=%(binding_id)s
        and work_item_id=%(work_item_id)s for update""", {"binding_id": binding_id, "work_item_id": work_item_id})
    row = cursor.fetchone()
    if not row or row[1] != binding_id or row[5] != "core":
        raise ValueError("ceo_core_work_not_current")
    evidence = row[11] if isinstance(row[11], dict) else {}
    task = validate_admin_task(evidence.get("admin_task"), binding_id)
    if task["capability"] != _CEO_CORE_CAPABILITY or evidence.get("admin_task_sha256") != admin_task_sha256(task):
        raise ValueError("ceo_core_descriptor_changed")
    version = work_version({"work_item_id":row[0], "updated_at":row[9].isoformat() if hasattr(row[9],"isoformat") else row[9],
                            "status":row[4], "worker_run_id":row[12]})
    if expected_version is not None and (version != expected_version or row[4] != "open"):
        raise ValueError("ceo_core_work_version_changed")
    cursor.execute("""select m.content from public.charlie_conversation_messages m
        join public.charlie_conversation_threads t on t.thread_id=m.thread_id
        where m.message_id=%(source)s and m.role='owner' and t.binding_id=%(binding_id)s""",
        {"source":row[13], "binding_id":binding_id})
    source = cursor.fetchone()
    if not source:
        raise ValueError("ceo_core_owner_source_changed")
    cursor.execute("select scope_json from public.charlie_delegation_policies where policy_id=%(policy)s and enabled",{"policy":task["policy_id"]})
    policy=cursor.fetchone()
    if not policy or not isinstance(policy[0],dict):raise ValueError("ceo_core_current_policy_denied")
    cursor.execute("select status from public.charlie_executive_goals where goal_id=%(goal)s for update",{"goal":task["goal_id"]})
    if cursor.fetchone()!=("active",):raise ValueError("ceo_core_goal_not_current")
    _ceo_core_source_qualifies(cursor,binding_id,row[13],source[0],task["arguments"],task["goal_id"],policy[0])
    return row, task, admin_task_sha256(task)


def authorize_and_record_ceo_core_command(cursor, lease, *, work_item_id, expected_version):
    """Reserve one durable engineering preparation, in the AWI claim transaction."""
    from decimal import Decimal
    import re
    if (not _ceo_lease(lease) or not _ceo_identifier(work_item_id)
            or not isinstance(expected_version,str) or not re.fullmatch(r"[A-F0-9]{12}",expected_version)):
        return {"allowed":False,"status":"ceo_core_claim_fields_required","created":False}
    attempted = False
    try:
        contract = _ceo_command_guard(cursor,lease)
        row,task,digest = _ceo_core_task_locked(cursor,lease["binding_id"],work_item_id,expected_version=expected_version)
        if row[12] is not None or row[11].get("ceo_core_command_id") is not None:
            raise ValueError("ceo_core_existing_durable_command_requires_reconciliation")
        scope=contract["scope"]
        if (task["policy_id"]!=contract["policy_id"] or task["capability"] not in scope["allowed_capabilities"]
                or task["resource_id"] not in scope["allowed_resource_ids"] or task["goal_id"] not in scope["allowed_goal_ids"]
                or Decimal(task["arguments"]["model_cost_limit"])>Decimal(contract["max_cost"])):
            raise ValueError("ceo_core_current_policy_denied")
        cursor.execute("select status from public.charlie_executive_goals where goal_id=%(goal)s for update",{"goal":task["goal_id"]})
        if cursor.fetchone()!=("active",): raise ValueError("ceo_core_goal_not_current")
        key=f"ceo-core:{lease['binding_id']}:{work_item_id}:{expected_version}:{digest}"
        command_id="CMD-"+hashlib.sha256(key.encode()).hexdigest()[:20].upper()
        mission_id="CEO-CORE-"+hashlib.sha256(key.encode()).hexdigest()[:24].upper()
        marker={"version":_CEO_CORE_VERSION,"source_kind":"admin_work_item","command_id":command_id,"mission_id":mission_id,
            "binding_id":lease["binding_id"],"work_item_id":work_item_id,"source_message_id":row[13],
            "source_version":expected_version,"policy_id":task["policy_id"],"goal_id":task["goal_id"],
            "capability":_CEO_CORE_CAPABILITY,"resource_id":_CEO_CORE_RESOURCE,"effect":"engineering_prepare",
            "task_sha256":digest,"scope_hash":contract["scope_sha256"]}
        payload={"version":"charlie_ceo_core_command_v1","mission_binding":marker,
                 "task":task,"dispatch_lease":dict(lease),"model_cost_limit":task["arguments"]["model_cost_limit"]}
        cursor.execute("select command_id,payload_json from public.charlie_control_commands where idempotency_key=%(key)s",{"key":key})
        old=cursor.fetchone()
        if old:
            if old!=(command_id,payload): raise ValueError("ceo_core_command_replay_conflict")
            return {"allowed":True,"created":False,"status":"duplicate_no_dispatch","command_id":command_id,"mission_id":mission_id}
        cursor.execute("select count(*) from public.charlie_control_commands where policy_id=%(policy)s",{"policy":contract["policy_id"]})
        used=cursor.fetchone()[0]
        if type(used) is not int or (contract["max_actions"] and used>=contract["max_actions"]):
            raise ValueError("ceo_core_action_limit_held")
        _ceo_command_guard(cursor,lease)
        attempted=True
        cursor.execute("""insert into public.charlie_control_commands
            (command_id,idempotency_key,mission_id,goal_id,command_type,authority_tier,policy_id,status,payload_json)
            values(%(id)s,%(key)s,null,%(goal)s,'core_engineering_task',%(tier)s,%(policy)s,'authorized',%(payload)s::jsonb)
            on conflict(idempotency_key) do nothing returning command_id""",
            {"id":command_id,"key":key,"goal":task["goal_id"],"tier":contract["authority_tier"],
             "policy":contract["policy_id"],"payload":json.dumps(payload,allow_nan=False)})
        if cursor.fetchone()!=(command_id,): raise ValueError("ceo_core_reservation_unproven")
        _ceo_command_guard(cursor,lease)
        return {"allowed":True,"created":True,"status":"ceo_core_command_reserved","command_id":command_id,
            "mission_id":mission_id,"mission_binding":marker,"task":task,"model_cost_limit":payload["model_cost_limit"]}
    except Exception as exc:
        if attempted: raise
        return {"allowed":False,"created":False,"status":str(exc) if isinstance(exc,ValueError) else "ceo_core_reservation_unavailable",
                "reconciliation_required":not isinstance(exc,ValueError),"retry_permitted":False,"error_type":type(exc).__name__}


def verify_ceo_core_command_cursor(cursor, mission_id, command_id, *, phase):
    """Current durable authority on the caller's SAME bounded transaction.

    Original tick lease is provenance only. Current source, scope, owner and
    policy plus CORE's own generation/lease remain required at every effect.
    No request budget, provider permission or supervisor authority is minted.
    """
    from decimal import Decimal
    try:
        if (phase not in {"dispatch","claim","model_reservation","effect","finalize","reconcile"}
                or not _ceo_identifier(mission_id) or not _ceo_identifier(command_id)
                or getattr(getattr(cursor,"connection",None),"autocommit",None) is not False):
            raise ValueError("ceo_core_current_transaction_required")
        cursor.execute("""select extract(epoch from current_setting('statement_timeout')::interval)*1000,
            extract(epoch from current_setting('lock_timeout')::interval)*1000,
            extract(epoch from current_setting('idle_in_transaction_session_timeout')::interval)*1000""")
        caps=cursor.fetchone()
        if (not isinstance(caps,(tuple,list)) or len(caps)!=3 or any(type(v) is bool or not 0<float(v)<=cap
                for v,cap in zip(caps,(3000,1000,10000)))):
            raise ValueError("ceo_effective_bounds_required")
        # Obtain immutable command binding before locks; then re-read under lock.
        cursor.execute("select payload_json from public.charlie_control_commands where command_id=%(id)s",{"id":command_id})
        first=cursor.fetchone(); payload=first[0] if first else None
        if (not isinstance(payload,dict) or set(payload)!={"version","mission_binding","task","dispatch_lease","model_cost_limit"}
                or payload["version"]!="charlie_ceo_core_command_v1" or not _ceo_lease(payload["dispatch_lease"])):
            raise ValueError("ceo_core_command_not_bound")
        marker=payload["mission_binding"]; old=payload["dispatch_lease"]
        marker_fields={"version","source_kind","command_id","mission_id","binding_id","work_item_id","source_message_id",
            "source_version","policy_id","goal_id","capability","resource_id","effect","task_sha256","scope_hash"}
        if (not isinstance(marker,dict) or set(marker)!=marker_fields or marker.get("version")!=_CEO_CORE_VERSION
                or marker.get("mission_id")!=mission_id or marker.get("command_id")!=command_id
                or marker.get("binding_id")!=old["binding_id"]):
            raise ValueError("ceo_core_mission_binding_denied")
        cursor.execute("""select row_to_json(s),json_build_object(
            'policy_id',p.policy_id,'capability',p.capability,'scope_json',p.scope_json,
            'authority_tier',p.authority_tier,'enabled',p.enabled,'expires_at',p.expires_at,
            'max_actions',p.max_actions,'max_cost',p.max_cost,'rollback_required',p.rollback_required,
            'deterministic_gate_required',p.deterministic_gate_required),b.status
            from app_private.charlie_executive_worker_state s
            join public.charlie_owner_bindings b on b.binding_id=s.binding_id
            join public.charlie_delegation_policies p on p.policy_id=s.policy_id
            where s.binding_id=%(binding)s and s.worker_key='charlie-ceo-v1' for update of s,p,b""",{"binding":old["binding_id"]})
        current=cursor.fetchone()
        if not current: raise ValueError("ceo_core_policy_unavailable")
        cursor.execute("select clock_timestamp()")
        contract=_ceo_policy_contract(current[0],current[1],current[2],old["binding_id"],None,_ceo_time(cursor.fetchone()[0]))
        state=current[0]
        if (type(state.get("generation")) is not int or state["generation"]<old["generation"]
                or state["expected_service_id"]!=old["service_id"] or state["expected_source_revision"]!=old["source_revision"]
                or contract["scope_sha256"]!=old["policy_scope_sha256"] or marker.get("scope_hash")!=contract["scope_sha256"]):
            raise ValueError("ceo_core_source_or_scope_changed")
        kind=marker.get("source_kind")
        if kind=="executive_goal":
            task,source_version=_ceo_core_goal_task_locked(cursor,old["binding_id"],marker.get("work_item_id"),contract)
            digest=hashlib.sha256(json.dumps(task,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
            if (source_version!=marker.get("source_version") or marker.get("source_message_id") is not None):
                raise ValueError("ceo_core_goal_source_changed")
            key=f"ceo-core-goal:{old['binding_id']}:{task['goal_id']}:{source_version}:{digest}:{contract['scope_sha256']}"
        elif kind=="admin_work_item":
            row,task,digest=_ceo_core_task_locked(cursor,old["binding_id"],marker.get("work_item_id"))
            allowed_work_states=("in_progress","waiting_external","waiting_owner","done") if phase=="reconcile" else ("in_progress","waiting_external")
            if (row[12]!=command_id or row[13]!=marker.get("source_message_id") or row[4] not in allowed_work_states):
                raise ValueError("ceo_core_work_binding_changed")
            key=f"ceo-core:{old['binding_id']}:{marker['work_item_id']}:{marker['source_version']}:{digest}"
        else:
            raise ValueError("ceo_core_source_kind_denied")
        if (task!=payload["task"] or digest!=marker.get("task_sha256") or task["policy_id"]!=contract["policy_id"]
                or task["goal_id"]!=marker.get("goal_id") or task["capability"]!=_CEO_CORE_CAPABILITY
                or task["resource_id"]!=_CEO_CORE_RESOURCE or marker.get("effect")!="engineering_prepare"):
            raise ValueError("ceo_core_work_binding_changed")
        if (command_id!="CMD-"+hashlib.sha256(key.encode()).hexdigest()[:20].upper()
                or mission_id!="CEO-CORE-"+hashlib.sha256(key.encode()).hexdigest()[:24].upper()
                or marker["policy_id"]!=contract["policy_id"] or marker["capability"]!=_CEO_CORE_CAPABILITY
                or marker["resource_id"]!=_CEO_CORE_RESOURCE):
            raise ValueError("ceo_core_command_identity_changed")
        scope=contract["scope"]
        if (task["capability"] not in scope["allowed_capabilities"] or task["resource_id"] not in scope["allowed_resource_ids"]
                or task["goal_id"] not in scope["allowed_goal_ids"]
                or Decimal(payload["model_cost_limit"])!=Decimal(task["arguments"]["model_cost_limit"])
                or Decimal(payload["model_cost_limit"])>Decimal(contract["max_cost"])):
            raise ValueError("ceo_core_policy_denied")
        cursor.execute("select status from public.charlie_executive_goals where goal_id=%(goal)s for update",{"goal":task["goal_id"]})
        if cursor.fetchone()!=("active",): raise ValueError("ceo_core_goal_not_current")
        cursor.execute("select policy_id,status,mission_id,payload_json from public.charlie_control_commands where command_id=%(id)s for update",{"id":command_id})
        command=cursor.fetchone()
        allowed_status=("authorized","running","succeeded") if phase=="reconcile" else ("authorized","running")
        if not command or command[0]!=contract["policy_id"] or command[1] not in allowed_status or command[2]!=mission_id or command[3]!=payload:
            raise ValueError("ceo_core_command_revoked_or_changed")
        cursor.execute("select pg_advisory_xact_lock(hashtextextended(%(mission_id)s,0))",{"mission_id":mission_id})
        cursor.execute("select status,metadata_json,title,raw_text from public.charlie_missions where mission_id=%(id)s for update",{"id":mission_id})
        mission=cursor.fetchone()
        if (not mission or not isinstance(mission[1],dict) or mission[1].get("ceo_delegation")!=marker
                or mission[0] in ("rejected","paused") and phase not in ("reconcile","dispatch")):
            raise ValueError("ceo_core_canonical_mission_changed")
        args=task["arguments"]
        expected_scope={"repository":args["repository"],"allowed_paths":args["requested_paths"],
            "forbidden_actions":["merge","deploy","production_write","permission_change","payment"]}
        if (len(mission)!=4 or mission[2]!=args["title"] or mission[3]!=args["instructions"]
                or mission[1].get("execution_scope")!=expected_scope or mission[1].get("acceptance_criteria")!=args["acceptance_criteria"]):
            raise ValueError("ceo_core_canonical_task_scope_changed")
        cursor.execute("select count(*) from public.charlie_control_commands where policy_id=%(policy)s",{"policy":contract["policy_id"]})
        used=cursor.fetchone()[0]
        if type(used) is not int or (contract["max_actions"] and used>contract["max_actions"]):
            raise ValueError("ceo_core_action_limit_changed")
        return {"allowed":True,"status":"ceo_core_current","command_id":command_id,"mission_id":mission_id,
            "capability":_CEO_CORE_CAPABILITY,"resource_id":_CEO_CORE_RESOURCE,"policy_id":contract["policy_id"],
            "model_cost_limit":payload["model_cost_limit"],"scope_hash":contract["scope_sha256"],"task":task,
            "rollback_required":contract["rollback_required"],"deterministic_gate_required":contract["deterministic_gate_required"],
            "business_completion_claim":False}
    except Exception as exc:
        return {"allowed":False,"status":str(exc) if isinstance(exc,ValueError) else "ceo_core_current_authority_unknown",
            "command_id":command_id,"mission_id":mission_id,"error_type":type(exc).__name__,"business_completion_claim":False,
            "reconciliation_required":not isinstance(exc,ValueError),"retry_permitted":False}


def verify_ceo_core_mission(mission, *, phase, database_url=None, connect_factory=None):
    metadata=mission.get("metadata") if isinstance(mission,dict) and isinstance(mission.get("metadata"),dict) else {}
    if "ceo_delegation" not in metadata:
        return {"allowed":True,"status":"legacy_untyped","typed":False}
    marker=metadata["ceo_delegation"]
    if not isinstance(marker,dict) or marker.get("version")!=_CEO_CORE_VERSION:
        return {"allowed":False,"status":"ceo_core_family_invalid","typed":True}
    try:
        with _ceo_bounded_connection(database_url,connect_factory,read_only=False) as connection:
            with connection.cursor() as cursor:
                result=verify_ceo_core_command_cursor(cursor,mission.get("mission_id"),marker.get("command_id"),phase=phase)
        return {**result,"typed":True}
    except Exception as exc:
        return {"allowed":False,"status":"ceo_core_current_authority_unknown","typed":True,"error_type":type(exc).__name__,
                "reconciliation_required":True,"retry_permitted":False}



def resume_ceo_core_dispatch(cursor, lease, work_item_id):
    """Reconcile a committed reservation by exact durable identity; never reissue."""
    from decimal import Decimal
    contract=_ceo_command_guard(cursor,lease)
    row,task,digest=_ceo_core_task_locked(cursor,lease["binding_id"],work_item_id)
    evidence=row[11]; command_id=evidence.get("ceo_core_command_id")
    cursor.execute("select policy_id,status,mission_id,payload_json from public.charlie_control_commands where command_id=%(id)s for update",{"id":command_id})
    saved=cursor.fetchone(); payload=saved[3] if saved else None
    if (not saved or saved[0]!=contract["policy_id"] or saved[1] not in ("authorized","running")
            or not isinstance(payload,dict) or payload.get("version")!="charlie_ceo_core_command_v1"
            or payload.get("task")!=task or not _ceo_lease(payload.get("dispatch_lease"))):
        raise ValueError("ceo_core_saved_reservation_denied")
    old=payload["dispatch_lease"]; marker=payload.get("mission_binding")
    if (not isinstance(marker,dict) or marker!=evidence.get("ceo_core_mission_binding")
            or marker.get("command_id")!=command_id or marker.get("task_sha256")!=digest
            or marker.get("source_message_id")!=row[13] or row[12]!=command_id
            or marker.get("mission_id")!=evidence.get("ceo_core_mission_id")
            or saved[2] not in (None,marker["mission_id"])
            or any(old[k]!=lease[k] for k in ("binding_id","service_id","source_revision","policy_scope_sha256"))
            or task["goal_id"] not in contract["scope"]["allowed_goal_ids"]
            or task["capability"] not in contract["scope"]["allowed_capabilities"]
            or task["resource_id"] not in contract["scope"]["allowed_resource_ids"]
            or Decimal(payload["model_cost_limit"])>Decimal(contract["max_cost"])):
        raise ValueError("ceo_core_saved_scope_changed")
    cursor.execute("select status from public.charlie_executive_goals where goal_id=%(goal)s for update",{"goal":task["goal_id"]})
    if cursor.fetchone()!=("active",):raise ValueError("ceo_core_goal_not_current")
    _ceo_command_guard(cursor,lease)
    return {"success":True,"allowed":True,"created":False,"status":"ceo_core_saved_dispatch_reconciled",
            "command_id":command_id,"mission_id":marker["mission_id"],"mission_binding":marker,"task":task}



def ceo_core_mission_operation(lease, *, operation, mission=None, mission_id=None,
        database_url=None, connect_factory=None):
    """Fixed existing mission APIs on the current strict bounded transaction.

    This is no transport/factory alternative: the existing email_store utility
    exclusively owns connect/bootstrap/commit/rollback/close; legacy mission
    helpers only borrow its already-current connection for this one operation.
    """
    from contextlib import contextmanager
    from modules.charlie import mission_store
    if operation not in ("record","get"):
        raise ValueError("ceo_core_fixed_mission_operation_required")
    with _ceo_bounded_connection(database_url,connect_factory,read_only=False) as connection:
        with connection.cursor() as cursor:
            _ceo_command_guard(cursor,lease)
            @contextmanager
            def borrowed(_unused):
                yield connection
            kwargs={"database_url":"ceo-existing-bounded-connection","connect_factory":borrowed}
            if operation=="record":
                if not isinstance(mission,dict) or not isinstance(mission.get("metadata"),dict):
                    raise ValueError("ceo_core_fixed_mission_required")
                marker=mission["metadata"].get("ceo_delegation")
                if (not isinstance(marker,dict) or marker.get("version")!=_CEO_CORE_VERSION
                        or marker.get("binding_id")!=lease["binding_id"]):
                    raise ValueError("ceo_core_fixed_mission_required")
                saved=(reserve_ceo_goal_delegation(cursor,lease,marker.get("work_item_id"))
                    if marker.get("source_kind")=="executive_goal" else resume_ceo_core_dispatch(cursor,lease,marker.get("work_item_id")))
                args=saved["task"]["arguments"]
                if (marker!=saved["mission_binding"] or mission.get("mission_id")!=saved["mission_id"]
                        or mission.get("status")!="new" or mission.get("title")!=args["title"]
                        or mission.get("raw_text")!=args["instructions"]
                        or mission["metadata"].get("acceptance_criteria")!=args["acceptance_criteria"]
                        or mission["metadata"].get("execution_scope")!={"repository":args["repository"],
                            "allowed_paths":args["requested_paths"],"forbidden_actions":["merge","deploy","production_write","permission_change","payment"]}):
                    raise ValueError("ceo_core_fixed_mission_scope_changed")
                result=mission_store.record_mission(mission,source_context={"source":"charlie_ceo_typed_delegation",
                    "binding_id":lease["binding_id"],"source_message_id":marker["source_message_id"]},exact_identity=True,**kwargs)
            elif operation=="get":
                result=mission_store.get_mission(mission_id,**kwargs)
            if operation=="record" and (not isinstance(result,tuple) or len(result)!=2 or result[1]>=400):
                raise ValueError("ceo_core_mission_mutation_rollback_required")
            _ceo_command_guard(cursor,lease)
        return result



def _ceo_core_source_qualifies(cursor,binding_id,source_message_id,content,args,goal_id,scope):
    """Qualify proposed details against canonical owned facts, never free prose authority.

    Natural requests/retained responsibilities need no owner JSON protocol.
    Finite paths, acceptance and cost must already be approved canonical goal
    constraints AND explicit current policy resources. Missing facts stay held.
    """
    from decimal import Decimal
    cursor.execute("""select title,objective,success_metrics_json,constraints_json from public.charlie_executive_goals
        where goal_id=%(goal)s and status='active'""",{"goal":goal_id})
    row=cursor.fetchone()
    if not row:raise ValueError("ceo_core_canonical_scope_facts_required")
    rule=_ceo_core_goal_rule(row[3])
    paths=rule.get("allowed_paths");criteria=rule.get("acceptance_criteria");limit=rule.get("model_cost_limit")
    if (not isinstance(paths,list) or not paths or any(not isinstance(v,str) for v in paths)
            or not isinstance(criteria,list) or not criteria or any(not isinstance(v,str) for v in criteria)
            or not isinstance(limit,str)):
        raise ValueError("ceo_core_canonical_scope_facts_required")
    if (not set(args["requested_paths"])<=set(paths)
            or any("core_path:"+path not in scope["allowed_resource_ids"] for path in args["requested_paths"])
            or not set(args["acceptance_criteria"])<=set(criteria)):
        raise ValueError("ceo_core_proposed_scope_not_approved")
    try:
        approved=Decimal(limit)
        if not approved.is_finite() or approved<0 or Decimal(args["model_cost_limit"])>approved:
            raise ValueError("ceo_core_canonical_cost_limit_denied")
    except (ValueError,TypeError):raise ValueError("ceo_core_canonical_cost_limit_denied") from None
    explicit=False
    try:explicit=_ceo_source_core_arguments(content)==args
    except ValueError:pass
    if explicit or (isinstance(content,str) and args["instructions"]==content.strip()):
        return True
    if (rule.get("source_message_id")==source_message_id and args["instructions"] in (row[1],rule.get("instructions"))):
        return True
    cursor.execute("""select t.open_context_json from public.charlie_conversation_threads t
        join public.charlie_conversation_messages m on m.thread_id=t.thread_id
        where t.binding_id=%(binding)s and m.message_id=%(source)s and m.role='owner'""",
        {"binding":binding_id,"source":source_message_id})
    saved=cursor.fetchone(); context=saved[0] if saved and isinstance(saved[0],dict) else {}
    commitments=context.get("commitments",[])
    if not isinstance(commitments,list) or len(commitments)>100:
        raise ValueError("ceo_core_owned_responsibility_unavailable")
    matches=[entry for entry in commitments if isinstance(entry,dict)
        and entry.get("source_message_id")==source_message_id and entry.get("goal_id")==goal_id
        and entry.get("request")==args["instructions"]]
    if len(matches)!=1:raise ValueError("ceo_core_owned_responsibility_not_exact")
    return True



def _ceo_core_goal_rule(constraints):
    if not isinstance(constraints,list):raise ValueError("ceo_core_canonical_scope_facts_required")
    rules=[entry["ceo_engineering"] for entry in constraints if isinstance(entry,dict) and set(entry)=={"ceo_engineering"}]
    if len(rules)!=1 or not isinstance(rules[0],dict):raise ValueError("ceo_core_canonical_scope_facts_required")
    required={"allowed_paths","acceptance_criteria","model_cost_limit"}
    if not required<=set(rules[0]) or not set(rules[0])<=required|{"title","instructions","source_message_id"}:
        raise ValueError("ceo_core_unqualified_template_conditions")
    return rules[0]



def _ceo_core_goal_task_locked(cursor,binding_id,goal_id,contract):
    """Existing owned goal/approved finite recipe; no synthetic message or AWI."""
    from decimal import Decimal
    scope=contract["scope"]
    if (goal_id not in scope["allowed_goal_ids"] or _CEO_CORE_CAPABILITY not in scope["allowed_capabilities"]
            or _CEO_CORE_RESOURCE not in scope["allowed_resource_ids"]):
        raise ValueError("ceo_core_goal_scope_denied")
    cursor.execute("""select goal_id,title,objective,status,success_metrics_json,constraints_json
        from public.charlie_executive_goals where goal_id=%(id)s for update""",{"id":goal_id})
    row=cursor.fetchone()
    if not row or row[0]!=goal_id or row[3]!="active":raise ValueError("ceo_core_goal_not_current")
    rule=_ceo_core_goal_rule(row[5])
    args=_ceo_core_arguments({"repository":_CEO_CORE_REPOSITORY,"title":rule.get("title",str(row[1] or "").strip()[:160]),
        "instructions":rule.get("instructions",row[2]),
        "acceptance_criteria":rule.get("acceptance_criteria"),"requested_paths":rule.get("allowed_paths"),
        "model_cost_limit":rule.get("model_cost_limit")})
    if (any("core_path:"+path not in scope["allowed_resource_ids"] for path in args["requested_paths"])
            or Decimal(args["model_cost_limit"])>Decimal(contract["max_cost"])):
        raise ValueError("ceo_core_goal_recipe_not_authorized")
    semantic={"goal_id":row[0],"title":row[1],"objective":row[2],"success_metrics":row[4],"constraints":row[5]}
    version=hashlib.sha256(json.dumps(semantic,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
    task={"version":"charlie_admin_task_v1","type":_CEO_CORE_CAPABILITY,"binding_id":binding_id,
        "policy_id":contract["policy_id"],"goal_id":goal_id,"capability":_CEO_CORE_CAPABILITY,
        "resource_id":_CEO_CORE_RESOURCE,"effect":"engineering_prepare","arguments":args}
    return task,version


def reserve_ceo_goal_delegation(cursor,lease,goal_id):
    contract=_ceo_command_guard(cursor,lease)
    task,version=_ceo_core_goal_task_locked(cursor,lease["binding_id"],goal_id,contract)
    digest=hashlib.sha256(json.dumps(task,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
    key=f"ceo-core-goal:{lease['binding_id']}:{goal_id}:{version}:{digest}:{contract['scope_sha256']}"
    command_id="CMD-"+hashlib.sha256(key.encode()).hexdigest()[:20].upper()
    mission_id="CEO-CORE-"+hashlib.sha256(key.encode()).hexdigest()[:24].upper()
    marker={"version":_CEO_CORE_VERSION,"source_kind":"executive_goal","command_id":command_id,
        "mission_id":mission_id,"binding_id":lease["binding_id"],"work_item_id":goal_id,"source_message_id":None,
        "source_version":version,"policy_id":contract["policy_id"],"goal_id":goal_id,"capability":_CEO_CORE_CAPABILITY,
        "resource_id":_CEO_CORE_RESOURCE,"effect":"engineering_prepare","task_sha256":digest,"scope_hash":contract["scope_sha256"]}
    payload={"version":"charlie_ceo_core_command_v1","mission_binding":marker,"task":task,
        "dispatch_lease":dict(lease),"model_cost_limit":task["arguments"]["model_cost_limit"]}
    cursor.execute("""select command_id from public.charlie_control_commands where goal_id=%(goal)s
        and command_type='core_engineering_task' and payload_json->'mission_binding'->>'source_kind'='executive_goal'
        and payload_json->'mission_binding'->>'binding_id'=%(binding)s
        and status in ('authorized','running','blocked') order by command_id limit 2 for update""",{"goal":goal_id,"binding":lease["binding_id"]})
    unresolved=cursor.fetchall()
    if any(row[0]!=command_id for row in unresolved):raise ValueError("ceo_core_goal_prior_work_unresolved")
    cursor.execute("select policy_id,status,mission_id,payload_json from public.charlie_control_commands where command_id=%(id)s for update",{"id":command_id})
    old=cursor.fetchone()
    created=False
    if old:
        p=old[3]
        if (old[0]!=contract["policy_id"] or old[1] not in ("authorized","running","succeeded")
                or not isinstance(p,dict) or set(p)!=set(payload)
                or any(p.get(k)!=v for k,v in payload.items() if k!="dispatch_lease")
                or not _ceo_lease(p["dispatch_lease"])
                or any(p["dispatch_lease"][k]!=lease[k] for k in ("binding_id","service_id","source_revision","policy_scope_sha256"))
                or p["dispatch_lease"]["generation"]>lease["generation"] or old[2] not in (None,mission_id)):
            raise ValueError("ceo_core_goal_saved_command_held")
    else:
        cursor.execute("select count(*) from public.charlie_control_commands where policy_id=%(policy)s",{"policy":contract["policy_id"]})
        used=cursor.fetchone()[0]
        if type(used) is not int or (contract["max_actions"] and used>=contract["max_actions"]):
            raise ValueError("ceo_core_action_limit_held")
        _ceo_command_guard(cursor,lease)
        cursor.execute("""insert into public.charlie_control_commands
            (command_id,idempotency_key,mission_id,goal_id,command_type,authority_tier,policy_id,status,payload_json)
            values(%(id)s,%(key)s,null,%(goal)s,'core_engineering_task',%(tier)s,%(policy)s,'authorized',%(payload)s::jsonb)
            on conflict(idempotency_key) do nothing returning command_id""",{"id":command_id,"key":key,"goal":goal_id,
            "tier":contract["authority_tier"],"policy":contract["policy_id"],"payload":json.dumps(payload,allow_nan=False)})
        if cursor.fetchone()!=(command_id,):raise ValueError("ceo_core_goal_reservation_unproven")
        created=True
    _ceo_command_guard(cursor,lease)
    return {"success":True,"allowed":True,"created":created,"command_id":command_id,"mission_id":mission_id,
            "mission_binding":marker,"task":task,"status":"ceo_core_goal_command_reserved"}


def bind_ceo_goal_mission(cursor,lease,reserved):
    _ceo_command_guard(cursor,lease)
    current=reserve_ceo_goal_delegation(cursor,lease,reserved["task"]["goal_id"])
    if any(current[k]!=reserved[k] for k in ("command_id","mission_id","mission_binding","task")):
        raise ValueError("ceo_core_goal_binding_changed")
    cursor.execute("select pg_advisory_xact_lock(hashtextextended(%(mission_id)s,0))",{"mission_id":current["mission_id"]})
    cursor.execute("select metadata_json from public.charlie_missions where mission_id=%(id)s for update",{"id":current["mission_id"]})
    row=cursor.fetchone()
    if not row or not isinstance(row[0],dict) or row[0].get("ceo_delegation")!=current["mission_binding"]:
        raise ValueError("ceo_core_goal_canonical_mission_changed")
    cursor.execute("""update public.charlie_control_commands set mission_id=%(mission)s
        where command_id=%(command)s and status in ('authorized','running','succeeded')
        and (mission_id is null or mission_id=%(mission)s)
        and payload_json->'mission_binding'=%(marker)s::jsonb returning command_id""",
        {"mission":current["mission_id"],"command":current["command_id"],"marker":json.dumps(current["mission_binding"])})
    if cursor.fetchone()!=(current["command_id"],):raise ValueError("ceo_core_goal_link_unproven")
    _ceo_command_guard(cursor,lease)


def ceo_core_reserved_mission(reserved):
    args=reserved["task"]["arguments"]
    return {"mission_id":reserved["mission_id"],"status":"new","title":args["title"],"raw_text":args["instructions"],
        "mission_type":"engineering preparation","approval_level":"LEVEL 3","metadata":{
            "ceo_delegation":reserved["mission_binding"],"owner_work":True,"created_from":"charlie_ceo_typed_delegation",
            "execution_scope":{"repository":args["repository"],"allowed_paths":args["requested_paths"],
                "forbidden_actions":["merge","deploy","production_write","permission_change","payment"]},
            "acceptance_criteria":args["acceptance_criteria"],"model_cost_limit":args["model_cost_limit"]}}



def _wake_ceo_goal_owners(goal_id,*,database_url=None,connect_factory=None):
    """After committed goal changes, wake only explicitly scoped active owners."""
    if not _ceo_identifier(goal_id):return
    with _ceo_bounded_connection(database_url,connect_factory,read_only=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute("""select s.binding_id from app_private.charlie_executive_worker_state s
                join public.charlie_owner_bindings b on b.binding_id=s.binding_id and b.status='active'
                join public.charlie_delegation_policies p on p.policy_id=s.policy_id
                where s.worker_key='charlie-ceo-v1' and s.enabled and p.enabled
                and p.capability='charlie.ceo.worker' and (p.expires_at is null or p.expires_at>clock_timestamp())
                and p.scope_json->>'binding_id'=s.binding_id
                and p.scope_json->'allowed_goal_ids' ? %(goal)s order by s.binding_id limit 101""",{"goal":goal_id})
            bindings=cursor.fetchall()
    for row in bindings[:100]:
        request_ceo_wake(row[0],reason="source_changed",database_url=database_url,connect_factory=connect_factory)



def _ceo_core_retained_progress(metadata,mission_id,command_id):
    """Safe retained technical truth only; never current effect authority."""
    import re
    if not isinstance(metadata,dict):return None
    prepared=metadata.get("ceo_core_preparation")
    if (isinstance(prepared,dict) and prepared.get("version")=="charlie_ceo_core_preparation_v1"
            and prepared.get("mission_id")==mission_id and prepared.get("command_id")==command_id
            and prepared.get("status")=="governed_preparation_complete_pending_source_admission"
            and all(prepared.get(k) is False for k in ("published","merged","deployed","business_completion_claim","source_admission_complete"))
            and isinstance(prepared.get("candidate_revision"),str)
            and re.fullmatch(r"[a-f0-9]{40}",prepared["candidate_revision"])):
        return {"status":"waiting_source_admission","candidate_revision":prepared["candidate_revision"],
            "next_action":"Governed private preparation is retained. Await current source admission and separately gated publication/release; business outcome is not complete.",
            "verified_outcome":False}
    wait=metadata.get("ceo_core_execution_wait")
    if (isinstance(wait,dict) and isinstance(wait.get("status"),str)
            and re.fullmatch(r"[a-z][a-z0-9_]{0,119}",wait["status"])
            and isinstance(wait.get("stage"),str) and re.fullmatch(r"[a-z0-9_]{1,60}",wait["stage"])
            and type(wait.get("attempt")) is int and 1<=wait["attempt"]<=20
            and type(wait.get("known_unspent")) is bool and type(wait.get("reconciliation_required")) is bool):
        # This is explicitly retained evidence. It does not assert that a
        # recovered running stage is still blocked or authorize any replay.
        return {"status":"retained_execution_wait","retained_wait_code":wait["status"],
            "retained_outcome_unknown":wait["reconciliation_required"] or not wait["known_unspent"],
            "known_unspent":wait["known_unspent"],"retry_permitted":False,"verified_outcome":False,
            "next_action":f"Reconcile retained CORE wait {wait['status']} at {wait['stage']} attempt {wait['attempt']} before claiming recovery or completion."}
    return None
