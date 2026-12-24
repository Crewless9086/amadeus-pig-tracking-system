"""Durable private work ledger for the first CHARLIE Admin release."""

from __future__ import annotations

import json
import hashlib
import math
import re
import uuid
from contextlib import contextmanager

from modules.charlie.mission_store import _connect, _database_url
from modules.charlie.private_store import stable_id


OPEN_STATUSES = ("open", "in_progress", "waiting_owner", "waiting_external")
WORK_ID = re.compile(r"AWI-[A-F0-9]{20}\Z")
ITEM_COLUMNS = "work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at,worker_result,evidence,worker_run_id"
ADMIN_TASK_CAPABILITY = "github_pr_scope_read"
ADMIN_TASK_REPOSITORY = "Crewless9086/amadeus-pig-tracking-system"
ADMIN_TASK_RESOURCE = "github_repository:" + ADMIN_TASK_REPOSITORY
ADMIN_TASK_AGENT = "charlie-release-auditor"
ADMIN_TASK_CURRENT_FENCE_SQL = """exists (
    select 1 from app_private.charlie_executive_worker_state s
    join public.charlie_owner_bindings b on b.binding_id=s.binding_id and b.status='active'
    join public.charlie_delegation_policies p on p.policy_id=s.policy_id
    where s.binding_id=%(binding_id)s and s.worker_key='charlie-ceo-v1'
      and s.enabled and s.activated_at <= clock_timestamp()
      and s.expected_service_id=%(service_id)s and s.expected_source_revision=%(source_revision)s
      and s.lease_id=%(lease_id)s::uuid and s.generation=%(generation)s
      and s.owner_instance_id=%(instance_id)s and s.owner_process_nonce=%(process_nonce)s::uuid
      and s.policy_scope_sha256=%(policy_scope_sha256)s
      and s.cycle_deadline_at > clock_timestamp() and s.lease_until > clock_timestamp()
      and p.enabled and (p.expires_at is null or p.expires_at > clock_timestamp())
)"""


def validate_admin_task(value, binding_id):
    """Validate a task proposal; this never grants execution authority."""
    keys = {"version", "type", "binding_id", "policy_id", "goal_id", "capability",
            "resource_id", "effect", "arguments"}
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("admin_task_shape_invalid")
    if value.get("type") == "core_engineering_task":
        from modules.charlie.executive_store import _ceo_core_arguments, _CEO_CORE_RESOURCE
        if (value["version"] != "charlie_admin_task_v1" or value["capability"] != "core_engineering_task"
                or value["binding_id"] != binding_id or value["resource_id"] != _CEO_CORE_RESOURCE
                or value["effect"] != "engineering_prepare"
                or any(not isinstance(value[k], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value[k])
                       for k in ("binding_id", "policy_id", "goal_id"))):
            raise ValueError("core_task_scope_invalid")
        _ceo_core_arguments(value["arguments"])
        return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))
    if (value["version"] != "charlie_admin_task_v1"
            or value["type"] != ADMIN_TASK_CAPABILITY
            or value["capability"] != ADMIN_TASK_CAPABILITY
            or value["binding_id"] != binding_id or not binding_id
            or value["resource_id"] != ADMIN_TASK_RESOURCE
            or value["effect"] != "read_only"):
        raise ValueError("admin_task_scope_invalid")
    for key in ("binding_id", "policy_id", "goal_id"):
        if (not isinstance(value[key], str) or not 1 <= len(value[key]) <= 128
                or not re.fullmatch(r"[A-Za-z0-9_.:-]+", value[key])):
            raise ValueError("admin_task_identity_invalid")
    args = value["arguments"]
    if (not isinstance(args, dict) or set(args) != {"repository", "pull_request_number"}
            or args["repository"] != ADMIN_TASK_REPOSITORY
            or type(args["pull_request_number"]) is not int
            or not 1 <= args["pull_request_number"] <= 2147483647):
        raise ValueError("admin_task_target_invalid")
    return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))


def admin_task_sha256(task):
    return hashlib.sha256(json.dumps(task, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def create_work_item(binding_id, source_message_id, title, *, details="", assigned_agent="charlie",
                     next_action="", due_at=None, task_descriptor=None, database_url=None, connect_factory=None):
    binding_id = str(binding_id or "").strip()
    source_message_id = str(source_message_id or "").strip()
    title = str(title or "").strip()[:500]
    if not binding_id or not source_message_id or not title:
        return {"success": False, "status": "work_item_fields_required"}, 400
    evidence = {}
    if task_descriptor is not None:
        try:
            task = validate_admin_task(task_descriptor, binding_id)
        except ValueError as exc:
            return {"success": False, "status": str(exc)}, 400
        assigned_agent = "core" if task["type"] == "core_engineering_task" else ADMIN_TASK_AGENT
        if assigned_agent == "core":
            from modules.charlie.executive_store import prepare_ceo_core_task_descriptor
            qualified = prepare_ceo_core_task_descriptor(binding_id, source_message_id,
                arguments=task["arguments"], goal_id=task["goal_id"], database_url=database_url,
                connect_factory=connect_factory)
            if qualified.get("allowed") is not True or qualified.get("task_descriptor") != task:
                return {"success": False, "status": "core_task_source_and_policy_required"}, 403
        evidence = {"admin_task": task, "admin_task_sha256": admin_task_sha256(task),
                    "business_completed": False, "write_authority": False}
    work_item_id = stable_id("AWI", source_message_id)
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_admin_work_items
                        (work_item_id,binding_id,source_message_id,title,details,assigned_agent,next_action,due_at,evidence)
                    select %(id)s,%(binding)s,%(source)s,%(title)s,%(details)s,%(agent)s,%(next)s,%(due)s,%(evidence)s::jsonb
                    from public.charlie_conversation_messages m
                    join public.charlie_conversation_threads t on t.thread_id=m.thread_id
                    where m.message_id=%(source)s and t.binding_id=%(binding)s and m.role='owner'
                    on conflict (source_message_id) do nothing
                    returning work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at,worker_result,evidence,worker_run_id
                """, {
                    "id": work_item_id, "binding": binding_id, "source": source_message_id,
                    "title": title, "details": str(details or "")[:4000],
                    "agent": str(assigned_agent or "charlie")[:100],
                    "next": str(next_action or "")[:1000], "due": due_at,
                    "evidence": json.dumps(evidence, sort_keys=True, allow_nan=False),
                })
                row = cursor.fetchone()
                created = bool(row)
                if not row:
                    cursor.execute("""
                        select work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at,worker_result,evidence,worker_run_id
                        from public.charlie_admin_work_items
                        where source_message_id=%(source)s and binding_id=%(binding)s
                    """, {"source": source_message_id, "binding": binding_id})
                    row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "work_item_create_failed", "error_type": type(exc).__name__}, 503
    if not row:
        return {"success": False, "status": "work_item_source_collision"}, 409
    item = _item(row)
    if task_descriptor is not None and (item.get("evidence") or {}).get("admin_task") != task:
        return {"success": False, "status": "work_item_task_replay_conflict"}, 409
    item["created"] = created
    if created and task_descriptor is not None:
        try:
            from modules.charlie.executive_store import request_ceo_wake
            request_ceo_wake(binding_id, reason="source_changed", database_url=database_url,
                             connect_factory=connect_factory)
        except Exception:
            pass  # The committed canonical task remains; the 15-minute sweep recovers.
    return {"success": True, "status": "work_item_created" if created else "work_item_already_recorded",
            "work_item": item}, 201 if created else 200


@contextmanager
def _work_read_cursor(database_url, connect_factory, read_bounded, transaction_managed=False, managed_scope=None):
    if (type(transaction_managed) is not bool or (transaction_managed and not read_bounded)
            or (not transaction_managed and managed_scope is not None)):
        raise ValueError("admin_managed_read_scope_invalid")
    if read_bounded:
        from modules.charlie.email_store import transaction
        with transaction(database_url=database_url, connect_factory=connect_factory, read_only=True,
                         transaction_managed=transaction_managed, managed_scope=managed_scope) as cursor:
            yield cursor
    else:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                yield cursor


def list_work_items(binding_id, *, include_closed=False, limit=20, database_url=None, connect_factory=None,
                    read_bounded=False, transaction_managed=False, managed_scope=None):
    binding_id = str(binding_id or "").strip()
    if not binding_id:
        return {"success": False, "status": "owner_binding_required", "items": []}, 400
    if type(read_bounded) is not bool:
        return {"success": False, "status": "admin_read_bounds_invalid", "items": []}, 400
    limit = max(1, min(int(limit or 20), 100))
    try:
        with _work_read_cursor(database_url, connect_factory, read_bounded, transaction_managed, managed_scope) as cursor:
                cursor.execute("""
                    select work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at,worker_result,evidence,worker_run_id
                    from public.charlie_admin_work_items
                    where binding_id=%(binding)s
                      and (%(closed)s or status in ('open','in_progress','waiting_owner','waiting_external'))
                    order by case when due_at is null then 1 else 0 end, due_at asc, updated_at desc
                    limit %(limit)s
                """, {"binding": binding_id, "closed": bool(include_closed), "limit": limit})
                rows = cursor.fetchall()
                email_ids = [str(row[0]) for row in rows if row[5] == "charlie-admin"]
                feedback = project_email_owner_feedback(cursor, binding_id, email_ids) if email_ids else {}
    except Exception as exc:
        return {"success": False, "status": "work_item_list_failed", "error_type": type(exc).__name__, "items": []}, 503
    items = [_item(row) for row in rows]
    for item in items:
        if item["work_item_id"] in feedback:
            item["owner_feedback"] = feedback[item["work_item_id"]]
    return {"success": True, "status": "work_items_ready", "items": items,
            "owner_feedback": list(feedback.values()),
            "summary": _summary(items, include_closed=include_closed)}, 200


def complete_work_item(binding_id, work_item_id, *, completion_note="Completed by owner", database_url=None, connect_factory=None):
    binding_id = str(binding_id or "").strip()
    work_item_id = str(work_item_id or "").strip().upper()
    if not binding_id or not WORK_ID.fullmatch(work_item_id):
        return {"success": False, "status": "exact_work_item_id_required"}, 400
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    update public.charlie_admin_work_items
                    set status='done', completion_note=%(note)s, completed_at=coalesce(completed_at,now()), updated_at=now()
                    where binding_id=%(binding)s and work_item_id=%(id)s
                      and status in ('open','waiting_owner','waiting_external')
                    returning work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at
                """, {"binding": binding_id, "id": work_item_id, "note": str(completion_note or "Completed by owner")[:1000]})
                row = cursor.fetchone()
                completed_now = bool(row)
                if not row:
                    cursor.execute("""
                        select work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at
                        from public.charlie_admin_work_items where binding_id=%(binding)s and work_item_id=%(id)s
                    """, {"binding": binding_id, "id": work_item_id})
                    row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "work_item_complete_failed", "error_type": type(exc).__name__}, 503
    if not row:
        return {"success": False, "status": "work_item_not_found"}, 404
    item = _item(row)
    if not completed_now and item["status"] == "done":
        return {"success": True, "status": "work_item_already_done", "work_item": item}, 200
    if not completed_now:
        return {"success": False, "status": "work_item_completion_conflict", "work_item": item}, 409
    return {"success": True, "status": "work_item_completed", "work_item": item}, 200


def record_worker_result(binding_id, work_item_id, *, agent_id, result, verified, next_action="", expected_run_id="",
                          database_url=None, connect_factory=None):
    """Close only after a delegated result passed the shared evidence checks."""
    binding_id = str(binding_id or "").strip()
    work_item_id = str(work_item_id or "").strip().upper()
    result = result if isinstance(result, dict) else {}
    if not binding_id or not WORK_ID.fullmatch(work_item_id) or not agent_id or not expected_run_id:
        return {"success": False, "status": "work_item_worker_identity_required"}, 400
    agent_evidence = result.get("agent") if isinstance(result.get("agent"), dict) else {}
    complete = bool(
        verified
        and result.get("success") is True
        and agent_evidence.get("agent_id") == agent_id
        and bool(agent_evidence.get("run_id"))
        and agent_evidence.get("evidence_sufficient") is True
        and (agent_id != "charlie-release-auditor" or result.get("release_gate_passed") is True)
    )
    status = "done" if complete else "waiting_external"
    note = str(result.get("direct_answer") or result.get("summary") or "")[:4000]
    evidence = {
        "agent": result.get("agent") or {}, "sources": result.get("sources") or [],
        "freshness": result.get("freshness") or {}, "confidence": result.get("confidence"),
        "verified": complete, "unresolved_questions": result.get("unresolved_questions") or [],
    }
    run_id = str((result.get("agent") or {}).get("run_id") or "")[:100]
    following = str(next_action or ("Report verified result to owner." if complete else "Retry the read-only review when its source is available."))[:1000]
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    update public.charlie_admin_work_items
                    set status=%(status)s, assigned_agent=%(agent)s, next_action=%(next)s,
                        worker_result=%(result)s::jsonb, evidence=%(evidence)s::jsonb,
                        worker_run_id=nullif(%(run_id)s,''),
                        completion_note=case when %(verified)s then %(note)s else completion_note end,
                        completed_at=case when %(verified)s then coalesce(completed_at,now()) else null end,
                        updated_at=now()
                    where binding_id=%(binding)s and work_item_id=%(id)s
                      and status='in_progress' and assigned_agent=%(agent)s
                      and worker_run_id=%(expected_run)s
                      and not (evidence ? 'admin_task')
                    returning work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at,worker_result,evidence,worker_run_id
                """, {"status": status, "agent": str(agent_id)[:100], "next": following,
                      "result": json.dumps(result, default=str), "evidence": json.dumps(evidence, default=str),
                      "run_id": run_id, "verified": complete, "note": note,
                      "binding": binding_id, "id": work_item_id, "expected_run": expected_run_id})
                row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "work_item_result_save_failed", "error_type": type(exc).__name__}, 503
    if not row:
        return {"success": False, "status": "work_item_run_stale"}, 409
    item = _item(row)
    return {"success": True, "status": "work_item_completed" if complete else "work_item_waiting_external",
            "work_item": item}, 200


def get_work_item(binding_id, work_item_id, *, database_url=None, connect_factory=None, read_bounded=False,
                  transaction_managed=False, managed_scope=None):
    if not binding_id or not WORK_ID.fullmatch(str(work_item_id or "")):
        return {"success": False, "status": "exact_work_item_id_required"}, 400
    if type(read_bounded) is not bool:
        return {"success": False, "status": "admin_read_bounds_invalid"}, 400
    try:
        with _work_read_cursor(database_url, connect_factory, read_bounded, transaction_managed, managed_scope) as cursor:
                cursor.execute(f"select {ITEM_COLUMNS} from public.charlie_admin_work_items "
                               "where binding_id=%(binding)s and work_item_id=%(id)s",
                               {"binding": binding_id, "id": work_item_id})
                row = cursor.fetchone()
                feedback = (project_email_owner_feedback(cursor, binding_id, [str(row[0])])
                            if row and row[5] == "charlie-admin" else {})
    except Exception as exc:
        return {"success": False, "status": "work_item_read_failed", "error_type": type(exc).__name__}, 503
    if not row:
        return {"success": False, "status": "work_item_not_found"}, 404
    item = _item(row)
    if item["work_item_id"] in feedback:
        item["owner_feedback"] = feedback[item["work_item_id"]]
    return {"success": True, "status": "work_item_ready", "work_item": item,
            "owner_feedback": list(feedback.values())}, 200


def work_version(item):
    return stable_id("V", item.get("work_item_id"), item.get("updated_at"),
                     item.get("status"), item.get("worker_run_id"))[2:14]


def claim_worker_run(binding_id, work_item_id, *, expected_version="", database_url=None, connect_factory=None):
    """Serialize one bounded read-only attempt; terminal or stale items cannot run."""
    if not binding_id or not WORK_ID.fullmatch(str(work_item_id or "")):
        return {"success": False, "status": "exact_work_item_id_required"}, 400
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f"select {ITEM_COLUMNS} from public.charlie_admin_work_items "
                               "where binding_id=%(binding)s and work_item_id=%(id)s for update",
                               {"binding": binding_id, "id": work_item_id})
                row = cursor.fetchone()
                if not row:
                    return {"success": False, "status": "work_item_not_found"}, 404
                item = _item(row)
                if (item["status"] not in {"open", "waiting_external", "waiting_owner"}
                        or item["assigned_agent"] != "charlie-release-auditor"
                        or "admin_task" in (item.get("evidence") or {})
                        or (expected_version and expected_version != work_version(item))):
                    return {"success": False, "status": "work_item_not_runnable", "work_item": item}, 409
                run_id = "CLAIM-" + uuid.uuid4().hex
                cursor.execute(f"update public.charlie_admin_work_items set status='in_progress', "
                               f"worker_run_id=%(run)s, updated_at=now() where binding_id=%(binding)s "
                               f"and work_item_id=%(id)s returning {ITEM_COLUMNS}",
                               {"binding": binding_id, "id": work_item_id, "run": run_id})
                updated = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "work_item_claim_failed", "error_type": type(exc).__name__}, 503
    return {"success": True, "status": "work_item_claimed", "run_claim": run_id, "work_item": _item(updated)}, 200


def claim_typed_worker_run(binding_id, work_item_id, *, worker_lease=None,
                           expected_version="", database_url=None, connect_factory=None):
    """Claim only after current same-transaction CEO policy/command admission."""
    from modules.charlie.executive_store import _ceo_lease
    if (not _ceo_lease(worker_lease) or worker_lease["binding_id"] != binding_id
            or not binding_id or not WORK_ID.fullmatch(str(work_item_id or ""))
            or not re.fullmatch(r"[A-F0-9]{12}", str(expected_version or ""))):
        return {"success": False, "status": "admin_task_current_lease_and_version_required"}, 403
    try:
        from modules.charlie.executive_store import authorize_and_record_ceo_admin_command, _ceo_command_guard
        from modules.charlie.email_store import transaction
        with transaction(database_url=database_url, connect_factory=connect_factory, read_only=False) as cursor:
                _ceo_command_guard(cursor, worker_lease)
                cursor.execute(f"select {ITEM_COLUMNS} from public.charlie_admin_work_items "
                               "where binding_id=%(binding)s and work_item_id=%(id)s for update",
                               {"binding": binding_id, "id": work_item_id})
                row = cursor.fetchone()
                if not row:
                    return {"success": False, "status": "work_item_not_found"}, 404
                item = _item(row)
                evidence = item.get("evidence") or {}
                task = validate_admin_task(evidence.get("admin_task"), binding_id)
                digest = admin_task_sha256(task)
                if (evidence.get("admin_task_sha256") != digest
                        or "admin_task_recovery" in evidence
                        or item["status"] not in {"open", "waiting_external", "waiting_owner"}
                        or item["assigned_agent"] != ADMIN_TASK_AGENT
                        or work_version(item) != expected_version):
                    return {"success": False, "status": "admin_task_not_current", "work_item": item}, 409
                key = f"ceo-admin:{binding_id}:{work_item_id}:{expected_version}:{digest}"
                admitted = authorize_and_record_ceo_admin_command(cursor, worker_lease,
                    capability=ADMIN_TASK_CAPABILITY, resource_id=ADMIN_TASK_RESOURCE,
                    work_item_id=work_item_id, expected_version=expected_version,
                    idempotency_key=key)
                if not isinstance(admitted, dict) or admitted.get("allowed") is not True:
                    return {"success": False, "status": "admin_task_authority_denied"}, 403
                if admitted.get("created") is not True:
                    return {"success": False, "status": "admin_task_command_already_recorded"}, 409
                run_id = admitted.get("claim_run_id")
                command_id = admitted.get("command_id")
                expected_run = "CLAIM-" + hashlib.sha256(("ceo-admin-run:" + key).encode("utf-8")).hexdigest()[:32]
                if (run_id != expected_run or not isinstance(command_id, str) or not command_id
                        or admitted.get("policy_id") != task["policy_id"]):
                    raise ValueError("admin_task_command_binding_invalid")
                evidence = {**evidence, "admin_task_command_id": command_id}
                cursor.execute(f"update public.charlie_admin_work_items set status='in_progress', "
                               f"worker_run_id=%(run)s,evidence=%(evidence)s::jsonb,updated_at=clock_timestamp() "
                               f"where binding_id=%(binding)s and work_item_id=%(id)s "
                               f"and {ADMIN_TASK_CURRENT_FENCE_SQL} returning {ITEM_COLUMNS}",
                               {**worker_lease, "run": run_id, "binding": binding_id, "id": work_item_id,
                                "evidence": json.dumps(evidence, allow_nan=False)})
                updated = cursor.fetchone()
                if not updated:
                    raise ValueError("admin_task_claim_unproven")
                _ceo_command_guard(cursor, worker_lease)
    except Exception as exc:
        return {"success": False, "status": "admin_task_claim_failed", "error_type": type(exc).__name__}, 503
    return {"success": True, "status": "admin_task_claimed", "run_claim": run_id,
            "command_id": command_id, "task": task, "work_item": _item(updated)}, 200


def record_typed_worker_result(binding_id, work_item_id, *, worker_lease=None,
                               command_id="", expected_run_id="", result=None,
                               database_url=None, connect_factory=None):
    """Retain one read result; task-read completion is not release or delivery."""
    from modules.charlie.executive_store import _ceo_lease
    if (not _ceo_lease(worker_lease) or worker_lease["binding_id"] != binding_id
            or not binding_id or not WORK_ID.fullmatch(str(work_item_id or ""))
            or not command_id or not expected_run_id):
        return {"success": False, "status": "admin_task_result_identity_required"}, 403
    result = result if isinstance(result, dict) else {}
    try:
        from modules.charlie.executive_store import verify_ceo_admin_command, _ceo_command_guard
        from modules.charlie.email_store import transaction
        with transaction(database_url=database_url, connect_factory=connect_factory, read_only=False) as cursor:
                _ceo_command_guard(cursor, worker_lease)
                cursor.execute(f"select {ITEM_COLUMNS} from public.charlie_admin_work_items "
                               "where binding_id=%(binding)s and work_item_id=%(id)s for update",
                               {"binding": binding_id, "id": work_item_id})
                row = cursor.fetchone()
                if not row:
                    return {"success": False, "status": "work_item_not_found"}, 404
                item = _item(row)
                evidence = dict(item.get("evidence") or {})
                task = validate_admin_task(evidence.get("admin_task"), binding_id)
                if (evidence.get("admin_task_sha256") != admin_task_sha256(task)
                        or item["status"] != "in_progress"
                        or item["assigned_agent"] != ADMIN_TASK_AGENT
                        or evidence.get("admin_task_command_id") != command_id
                        or item.get("worker_run_id") != expected_run_id):
                    return {"success": False, "status": "work_item_run_stale"}, 409
                verified = verify_ceo_admin_command(cursor, worker_lease, command_id)
                if not isinstance(verified, dict) or verified.get("allowed") is not True:
                    return {"success": False, "status": "admin_task_result_authority_denied"}, 403
                agent = result.get("agent") if isinstance(result.get("agent"), dict) else {}
                confidence = result.get("confidence")
                complete = bool(result.get("success") is True and result.get("read_completed") is True
                    and result.get("capability") == ADMIN_TASK_CAPABILITY
                    and result.get("review_target") == task["arguments"]
                    and result.get("write_authority") is False
                    and result.get("release_gate_passed") is not True
                    and agent.get("agent_id") == ADMIN_TASK_AGENT
                    and agent.get("evidence_sufficient") is True and agent.get("run_id")
                    and type(confidence) in (int, float) and math.isfinite(confidence) and confidence >= .96
                    and result.get("sources") and result.get("freshness"))
                evidence.update({"read_completed": complete, "business_completed": False,
                    "delivery_confirmed": False, "write_authority": False,
                    "command_id": command_id})
                state = "done" if complete else "waiting_external"
                cursor.execute("update public.charlie_control_commands set status=%(state)s, "
                               "result_json=%(result)s::jsonb,completed_at=clock_timestamp() "
                               "where command_id=%(command)s and status in ('authorized','running') "
                               f"and {ADMIN_TASK_CURRENT_FENCE_SQL} returning command_id",
                               {**worker_lease, "state": "succeeded" if complete else "failed", "command": command_id,
                                "result": json.dumps({"status": "read_completed" if complete else "read_unverified",
                                                      "work_item_id": work_item_id})})
                if not cursor.fetchone():
                    raise ValueError("admin_task_command_completion_unproven")
                cursor.execute(f"update public.charlie_admin_work_items set status=%(status)s, "
                    "worker_result=%(result)s::jsonb,evidence=%(evidence)s::jsonb, "
                    "next_action=%(next)s,completed_at=case when %(complete)s then clock_timestamp() else null end, "
                    f"updated_at=clock_timestamp() where binding_id=%(binding)s and work_item_id=%(id)s "
                    f"and {ADMIN_TASK_CURRENT_FENCE_SQL} returning {ITEM_COLUMNS}",
                    {**worker_lease, "status": state, "result": json.dumps(result, allow_nan=False, default=str),
                     "evidence": json.dumps(evidence, allow_nan=False), "complete": complete,
                     "next": "Read-only report retained; delivery and release remain separate." if complete
                         else "Read evidence remains unverified; reconcile before another governed attempt.",
                     "binding": binding_id, "id": work_item_id})
                updated = cursor.fetchone()
                if not updated:
                    raise ValueError("admin_task_result_save_unproven")
                _ceo_command_guard(cursor, worker_lease)
    except Exception as exc:
        return {"success": False, "status": "admin_task_result_save_failed", "error_type": type(exc).__name__}, 503
    return {"success": True, "status": "admin_task_read_completed" if complete else "admin_task_waiting_external",
            "work_item": _item(updated), "business_completed": False, "delivery_confirmed": False}, 200


def reconcile_interrupted_admin_task(binding_id, work_item_id, *, worker_lease=None,
                                     expected_version="", database_url=None, connect_factory=None):
    """Reconcile canonical read state only; no supplied result or operation replay."""
    from modules.charlie.executive_store import _ceo_lease
    if (not _ceo_lease(worker_lease) or worker_lease["binding_id"] != binding_id
            or not binding_id or not WORK_ID.fullmatch(str(work_item_id or ""))
            or not re.fullmatch(r"[A-F0-9]{12}", str(expected_version or ""))):
        return {"success": False, "status": "admin_task_current_lease_and_version_required"}, 403
    wrote = False
    try:
        from modules.charlie.executive_store import verify_ceo_admin_reconciliation, _ceo_command_guard
        from modules.charlie.email_store import transaction
        with transaction(database_url=database_url, connect_factory=connect_factory, read_only=False) as cursor:
                _ceo_command_guard(cursor, worker_lease)
                cursor.execute(f"select {ITEM_COLUMNS} from public.charlie_admin_work_items "
                               "where binding_id=%(binding)s and work_item_id=%(id)s for update",
                               {"binding": binding_id, "id": work_item_id})
                row = cursor.fetchone()
                if not row:
                    return {"success": False, "status": "work_item_not_found"}, 404
                item = _item(row)
                evidence = dict(item.get("evidence") or {})
                task = validate_admin_task(evidence.get("admin_task"), binding_id)
                digest = admin_task_sha256(task)
                command_id = evidence.get("admin_task_command_id")
                if (evidence.get("admin_task_sha256") != digest
                        or item["assigned_agent"] != ADMIN_TASK_AGENT
                        or work_version(item) != expected_version
                        or not isinstance(command_id, str)
                        or not re.fullmatch(r"CMD-[0-9A-F]{20}", command_id)):
                    return {"success": False, "status": "admin_task_reconciliation_not_current"}, 409
                checked = verify_ceo_admin_reconciliation(cursor, worker_lease, command_id)
                if (not isinstance(checked, dict) or checked.get("allowed") is not True
                        or checked.get("work_item_id") != work_item_id
                        or checked.get("command_id") != command_id
                        or checked.get("claim_run_id") != item.get("worker_run_id")):
                    return {"success": False, "status": "admin_task_reconciliation_denied"}, 403
                disposition = checked.get("disposition")
                if disposition == "already_recorded_read_only":
                    # The gate independently verifies the existing committed
                    # command/result/source identity. Never promote caller data.
                    if (item["status"] != "done" or evidence.get("read_completed") is not True
                            or evidence.get("business_completed") is not False
                            or evidence.get("delivery_confirmed") is not False):
                        return {"success": False, "status": "admin_task_saved_result_unproven"}, 409
                    _ceo_command_guard(cursor, worker_lease)
                    return {"success": True, "status": "admin_task_saved_read_reconciled",
                            "work_item": item, "historical_result": True, "retry_permitted": False,
                            "business_completed": False, "delivery_confirmed": False}, 200
                if disposition == "held_outcome_unknown":
                    if (item["status"] != "waiting_external"
                            or (evidence.get("admin_task_recovery") or {}).get("state") != "outcome_unknown"):
                        return {"success": False, "status": "admin_task_hold_unproven"}, 409
                    _ceo_command_guard(cursor, worker_lease)
                    return {"success": True, "status": "admin_task_outcome_unknown_held",
                            "work_item": item, "retry_permitted": False}, 200
                event_id = checked.get("interrupted_event_id")
                if (disposition != "hold_outcome_unknown_only" or item["status"] != "in_progress"
                        or not isinstance(event_id, str) or not event_id):
                    return {"success": False, "status": "admin_task_expiry_unproven"}, 409
                evidence["admin_task_recovery"] = {"version": "charlie_admin_recovery_v1",
                    "state": "outcome_unknown", "command_id": command_id,
                    "claim_run_id": item["worker_run_id"], "task_sha256": digest,
                    "interrupted_event_id": event_id}
                evidence.update({"read_completed": False, "business_completed": False,
                                 "delivery_confirmed": False, "write_authority": False})
                wrote = True
                cursor.execute("update public.charlie_control_commands set status='blocked', "
                    "result_json=%(result)s::jsonb,completed_at=null "
                    "where command_id=%(command)s and status in ('authorized','running') "
                    f"and {ADMIN_TASK_CURRENT_FENCE_SQL} returning command_id",
                    {**worker_lease, "command": command_id, "result": json.dumps({"status": "read_outcome_unknown",
                        "work_item_id": work_item_id, "interrupted_event_id": event_id})})
                if not cursor.fetchone():
                    raise ValueError("admin_task_hold_command_unproven")
                cursor.execute(f"update public.charlie_admin_work_items set status='waiting_external', "
                    "evidence=%(evidence)s::jsonb,completed_at=null, "
                    "next_action='Canonical read outcome is unknown; reconcile retained evidence before a newly authorized attempt.', "
                    f"updated_at=clock_timestamp() where binding_id=%(binding)s and work_item_id=%(id)s "
                    f"and {ADMIN_TASK_CURRENT_FENCE_SQL} returning {ITEM_COLUMNS}",
                    {**worker_lease, "evidence": json.dumps(evidence, allow_nan=False), "binding": binding_id, "id": work_item_id})
                saved = cursor.fetchone()
                if not saved:
                    raise ValueError("admin_task_hold_save_unproven")
                _ceo_command_guard(cursor, worker_lease)
    except Exception as exc:
        return {"success": False, "status": "admin_task_reconciliation_uncertain" if wrote
                else "admin_task_reconciliation_unavailable", "error_type": type(exc).__name__,
                "reconciliation_required": wrote, "retry_permitted": False}, 503
    return {"success": True, "status": "admin_task_outcome_unknown_held", "work_item": _item(saved),
            "retry_permitted": False, "business_completed": False, "delivery_confirmed": False}, 200


def retain_email_assessment(cursor, binding_id, source_message_id, lease_id, snapshot, packet):
    """Canonical ledger extension for the approved connector's tool-source family.

    Caller owns the atomic source/evidence transaction. The database independently
    requires the current private connector lease and exact owner-bound tool source;
    no email is rewritten as an authenticated owner's command.
    """
    from modules.charlie.gmail_client import MAILBOX, SCOPE, GmailError
    assessment = packet["assessment"]
    work_id = stable_id("AWI", source_message_id)
    status = "waiting_external" if assessment["disposition"] == "waiting_external" else "waiting_owner"
    cursor.execute("""select status,updated_at from public.charlie_admin_work_items
        where binding_id=%s and work_item_id=%s for update""", (binding_id,work_id))
    old_work = cursor.fetchone()
    reopen = (_email_done_reopen_evidence(cursor,binding_id,source_message_id,snapshot,packet,
                  current_done_version=old_work[1])
              if old_work and len(old_work)==2 and old_work[0] == "done" else None)
    evidence = {"source":packet["sources"],"assessment_only":True,"business_completed":False}
    if reopen:
        evidence["email_reopen"] = reopen
    cursor.execute("""insert into public.charlie_admin_work_items
        (work_item_id,binding_id,source_message_id,title,details,status,assigned_agent,next_action,due_at,worker_result,evidence,worker_run_id)
        select %(work)s,%(binding)s,m.message_id,%(title)s,%(details)s,%(status)s,'charlie-admin',
            %(next)s,%(due)s,%(result)s::jsonb,%(evidence)s::jsonb,%(run)s
        from public.charlie_conversation_messages m
        join public.charlie_conversation_threads t on t.thread_id=m.thread_id
        join public.charlie_owner_bindings b on b.binding_id=t.binding_id and b.status='active'
        join app_private.charlie_gmail_connections c on c.binding_id=b.binding_id
        where m.message_id=%(source)s and t.binding_id=%(binding)s and m.role='tool'
          and m.metadata_json->>'source'='gmail' and m.metadata_json->>'mailbox'=%(mailbox)s
          and m.metadata_json->>'thread_id'=%(thread)s and c.mailbox=%(mailbox)s and c.scope=%(scope)s
          and c.status='connected' and c.lease_id=%(lease)s and c.lease_until>clock_timestamp()
        on conflict(source_message_id) do update set
            status=case when charlie_admin_work_items.status='done' and %(reopen)s
                then excluded.status when charlie_admin_work_items.status in ('done','cancelled')
                then charlie_admin_work_items.status else excluded.status end,
            details=excluded.details,next_action=excluded.next_action,due_at=excluded.due_at,
            worker_result=excluded.worker_result,evidence=excluded.evidence,
            worker_run_id=excluded.worker_run_id,
            updated_at=case when charlie_admin_work_items.status='done' and not %(reopen)s
                then charlie_admin_work_items.updated_at else now() end
        where charlie_admin_work_items.binding_id=excluded.binding_id
            and charlie_admin_work_items.assigned_agent='charlie-admin'
        returning work_item_id""", {"work": work_id, "binding": binding_id,
            "source": source_message_id, "mailbox": MAILBOX, "scope": SCOPE, "lease": lease_id,
            "thread": snapshot["thread_id"], "title": assessment["title"], "details": assessment["summary"],
            "status": status, "next": assessment["next_action"], "due": assessment["due_at"],
            "result": json.dumps(packet, ensure_ascii=False, allow_nan=False),
            "evidence": json.dumps(evidence, ensure_ascii=False, allow_nan=False), "reopen":bool(reopen),
            "run": packet["agent"]["run_id"]})
    if not cursor.fetchone():
        raise GmailError("gmail_work_source_or_lease_collision")
    return work_id


def _item(row):
    return {
        "work_item_id": str(row[0]), "title": str(row[2] or ""), "details": str(row[3] or ""),
        "status": str(row[4] or ""), "assigned_agent": str(row[5] or "charlie"),
        "next_action": str(row[6] or ""), "due_at": row[7].isoformat() if row[7] else None,
        "created_at": row[8].isoformat() if row[8] else None,
        "updated_at": row[9].isoformat() if row[9] else None,
        **({"worker_result": row[10] or {}, "evidence": row[11] or {}, "worker_run_id": row[12]}
           if len(row) > 10 else {}),
    }


def validated_email_owner_feedback(value):
    """Closed read-result data, never an action, permission or completion claim."""
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("email_owner_feedback_projection_invalid")
    result, seen = [], set()
    for item in value:
        keys = {"version", "work_item_id", "source_sha256", "entries", "has_more",
                "assessment_only", "write_authority", "business_completed"}
        if (not isinstance(item, dict) or set(item) != keys
                or item["version"] != "email_owner_feedback_projection_v1"
                or not isinstance(item["work_item_id"], str) or not WORK_ID.fullmatch(item["work_item_id"])
                or not isinstance(item["source_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["source_sha256"])
                or item["work_item_id"] in seen or type(item["has_more"]) is not bool
                or item["assessment_only"] is not True or item["write_authority"] is not False
                or item["business_completed"] is not False or not isinstance(item["entries"], list)
                or not 1 <= len(item["entries"]) <= 5):
            raise ValueError("email_owner_feedback_projection_invalid")
        seen.add(item["work_item_id"])
        intent_ids = set()
        for entry in item["entries"]:
            if (not isinstance(entry, dict) or set(entry) != {"intent_id", "owner_message_id", "recorded_at",
                    "kind", "note", "recorded_card_version", "current_card_version_matches"}
                    or not isinstance(entry["intent_id"], str) or not re.fullmatch(r"INT-[A-F0-9]{20}", entry["intent_id"])
                    or entry["intent_id"] in intent_ids or not isinstance(entry["owner_message_id"], str)
                    or not re.fullmatch(r"MSG-[A-F0-9]{20}", entry["owner_message_id"])
                    or not isinstance(entry["recorded_at"], str) or not 1 <= len(entry["recorded_at"]) <= 64
                    or not isinstance(entry["kind"], str) or entry["kind"] not in {"note", "useful", "irrelevant"}
                    or not isinstance(entry["note"], str) or len(entry["note"]) > 1200 or "\x00" in entry["note"]
                    or (entry["kind"] == "note" and not entry["note"].strip())
                    or (entry["kind"] != "note" and entry["note"] != "")
                    or not isinstance(entry["recorded_card_version"], str)
                    or not re.fullmatch(r"[A-F0-9]{12}", entry["recorded_card_version"])
                    or type(entry["current_card_version_matches"]) is not bool):
                raise ValueError("email_owner_feedback_projection_invalid")
            intent_ids.add(entry["intent_id"])
        result.append(json.loads(json.dumps(item, ensure_ascii=False, allow_nan=False)))
    return result


def project_email_owner_feedback(cursor, binding_id, work_item_ids):
    """Read at most five executed canonical assertions per selected current-source AWI."""
    if (not isinstance(binding_id, str) or not binding_id or len(binding_id) > 128
            or not isinstance(work_item_ids, list) or len(work_item_ids) > 100
            or any(not isinstance(value, str) or not WORK_ID.fullmatch(value) for value in work_item_ids)):
        raise ValueError("email_owner_feedback_scope_invalid")
    selected = list(dict.fromkeys(work_item_ids))
    if not selected:
        return {}
    cursor.execute("""with current_owner as (
            select t.thread_id from public.charlie_owner_bindings b
            join public.charlie_conversation_threads t on t.binding_id=b.binding_id and t.status='active'
            where b.binding_id=%(binding)s and b.status='active'
        )
        select w.work_item_id,w.binding_id,o.thread_id,s.source_sha256,w.status,w.updated_at,w.worker_run_id,
               i.intent_id,i.owner_message_id,i.args_json,i.completed_at
        from public.charlie_admin_work_items w
        join public.charlie_email_sources s on s.binding_id=w.binding_id and s.work_item_id=w.work_item_id
        join public.charlie_conversation_messages m on m.message_id=w.source_message_id
        join current_owner o on o.thread_id=m.thread_id
        cross join lateral (
            select f.intent_id,f.owner_message_id,f.args_json,f.completed_at
            from public.charlie_owner_intents f
            join public.charlie_conversation_messages om on om.message_id=f.owner_message_id
                and om.thread_id=f.thread_id and om.role='owner'
            where f.thread_id=o.thread_id and f.intent_type='email_owner_feedback_v1'
              and f.status='executed' and f.confidence=1 and f.completed_at is not null
              and f.risk_flags_json='[]'::jsonb
              and f.args_json->>'work_item_id'=w.work_item_id
              and f.args_json->>'source_sha256'=s.source_sha256
            order by f.completed_at desc,f.intent_id desc limit 6
        ) i
        where w.binding_id=%(binding)s and w.work_item_id=any(%(work_ids)s)
          and w.assigned_agent='charlie-admin' and s.mailbox='charlnieuwendyk@gmail.com'
          and s.status='assessed' and m.role='tool' and m.metadata_json->>'source'='gmail'
          and m.metadata_json->>'mailbox'=s.mailbox and m.metadata_json->>'thread_id'=s.thread_id
          and (select count(*) from current_owner)=1
        order by w.work_item_id,i.completed_at desc,i.intent_id desc limit %(row_limit)s""",
        {"binding": binding_id, "work_ids": selected, "row_limit": len(selected) * 6})
    rows = cursor.fetchall()
    if len(rows) > len(selected) * 6:
        raise ValueError("email_owner_feedback_bound_exceeded")
    from modules.charlie.email_store import email_feedback_version
    projected, seen = {}, set()
    for row in rows:
        if len(row) != 11:
            raise ValueError("email_owner_feedback_row_invalid")
        work, owner, thread, source, status, updated, run, intent, message, args, recorded = row
        if (work not in selected or owner != binding_id or not isinstance(thread, str) or not thread
                or not isinstance(args, dict) or set(args) != {"work_item_id", "source_sha256", "version", "kind", "note"}
                or args["work_item_id"] != work or args["source_sha256"] != source
                or not isinstance(message, str) or intent != stable_id("INT", "email_feedback", binding_id, message, work)
                or intent in seen or not hasattr(recorded, "isoformat")):
            raise ValueError("email_owner_feedback_identity_invalid")
        seen.add(intent)
        current = email_feedback_version(binding_id, work, source, status, updated, run)
        entry = {"intent_id": intent, "owner_message_id": message, "recorded_at": recorded.isoformat(),
            "kind": args["kind"], "note": args["note"], "recorded_card_version": args["version"],
            "current_card_version_matches": args["version"] == current}
        item = projected.setdefault(work, {"version": "email_owner_feedback_projection_v1", "work_item_id": work,
            "source_sha256": source, "entries": [], "has_more": False,
            "assessment_only": True, "write_authority": False, "business_completed": False})
        if item["source_sha256"] != source:
            raise ValueError("email_owner_feedback_source_ambiguous")
        if len(item["entries"]) < 5:
            item["entries"].append(entry)
        else:
            item["has_more"] = True
    return {item["work_item_id"]: item for item in validated_email_owner_feedback(list(projected.values()))}


def email_owner_feedback_lines(value, limit=3):
    """Bounded private rendering of quoted owner assessment, with no task semantics."""
    if type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("email_owner_feedback_render_bound_invalid")
    items = validated_email_owner_feedback(value)
    lines = []
    for item in items:
        for entry in item["entries"]:
            label = {"note": "Owner note", "useful": "Owner assessment: useful",
                     "irrelevant": "Owner assessment: not relevant"}[entry["kind"]]
            note = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", entry["note"])
            note = " ".join(note.split())
            if len(note) > 160:
                note = note[:159].rstrip() + "…"
            line = label + (": " + json.dumps(note, ensure_ascii=False) if note else "")
            if not entry["current_card_version_matches"]:
                line += " (same email source; work changed since feedback)"
            lines.append(line)
            if len(lines) >= limit:
                break
        if len(lines) >= limit:
            break
    if lines:
        lines.append("Owner assessment only; no action authority or work completion is implied.")
    return lines


def _summary(items, *, include_closed=False):
    if not items:
        return "You have no CHARLIE work items recorded." if include_closed else "You have no open CHARLIE work items recorded."
    lines = []
    for item in items[:20]:
        lines.append(f"{item['work_item_id']} | {item['status']} | {item['title']}")
        if item.get("owner_feedback"):
            lines.extend(email_owner_feedback_lines([item["owner_feedback"]], limit=1))
    return ("Retained CHARLIE work:\n" if include_closed else "Open CHARLIE work:\n") + "\n".join(lines)



def claim_core_worker_run(binding_id, work_item_id, *, worker_lease=None, expected_version="",
        database_url=None, connect_factory=None):
    from modules.charlie.executive_store import (_ceo_lease, _ceo_command_guard,
        authorize_and_record_ceo_core_command)
    from modules.charlie.email_store import transaction
    if not _ceo_lease(worker_lease) or worker_lease["binding_id"] != binding_id:
        return {"success":False,"status":"core_task_current_lease_required"},403
    try:
        with transaction(database_url=database_url,connect_factory=connect_factory,read_only=False) as cursor:
            admitted=authorize_and_record_ceo_core_command(cursor,worker_lease,
                work_item_id=work_item_id,expected_version=expected_version)
            if admitted.get("allowed") is not True:
                unknown = admitted.get("reconciliation_required") is True
                return {"success":False,"status":admitted.get("status","core_task_denied"),
                    "reconciliation_required":unknown,"retry_permitted":False,
                    **({"error_type":admitted["error_type"]} if admitted.get("error_type") else {})},503 if unknown else 403
            if admitted.get("created") is not True:
                return {"success":False,"status":"core_task_already_reserved","reconciliation_required":True},409
            cursor.execute("""update public.charlie_admin_work_items set status='in_progress',
                worker_run_id=%(command)s,evidence=evidence||%(evidence)s::jsonb,updated_at=clock_timestamp()
                where binding_id=%(binding)s and work_item_id=%(work)s and status='open'
                returning work_item_id""",{"binding":binding_id,"work":work_item_id,"command":admitted["command_id"],
                "evidence":json.dumps({"ceo_core_command_id":admitted["command_id"],
                    "ceo_core_mission_id":admitted["mission_id"],"ceo_core_mission_binding":admitted["mission_binding"],
                    "business_completed":False})})
            if cursor.fetchone()!=(work_item_id,):raise ValueError("core_task_claim_unproven")
            _ceo_command_guard(cursor,worker_lease)
        return {"success":True,"status":"core_task_reserved_not_executed",**admitted},200
    except Exception as exc:
        return {"success":False,"status":"core_task_claim_unknown","reconciliation_required":True,
            "retry_permitted":False,"error_type":type(exc).__name__},503


def bind_core_worker_mission(binding_id, work_item_id, mission_id, *, worker_lease,
        command_id, database_url=None, connect_factory=None):
    from modules.charlie.executive_store import _ceo_command_guard,_ceo_core_task_locked
    from modules.charlie.email_store import transaction
    try:
        with transaction(database_url=database_url,connect_factory=connect_factory,read_only=False) as cursor:
            _ceo_command_guard(cursor,worker_lease)
            row,task,digest=_ceo_core_task_locked(cursor,binding_id,work_item_id)
            evidence=row[11]
            marker=evidence.get("ceo_core_mission_binding")
            if (row[12]!=command_id or evidence.get("ceo_core_command_id")!=command_id
                    or evidence.get("ceo_core_mission_id")!=mission_id or not isinstance(marker,dict)):
                raise ValueError("core_task_claim_changed")
            cursor.execute("select payload_json from public.charlie_control_commands where command_id=%(id)s and status='authorized' for update",{"id":command_id})
            saved=cursor.fetchone()
            if not saved or not isinstance(saved[0],dict) or saved[0].get("mission_binding")!=marker:
                raise ValueError("core_task_command_binding_changed")
            cursor.execute("select pg_advisory_xact_lock(hashtextextended(%(mission_id)s,0))",{"mission_id":mission_id})
            cursor.execute("select metadata_json from public.charlie_missions where mission_id=%(id)s for update",{"id":mission_id})
            current=cursor.fetchone()
            if not current or not isinstance(current[0],dict) or current[0].get("ceo_delegation")!=marker:
                raise ValueError("core_task_mission_binding_changed")
            cursor.execute("""update public.charlie_control_commands set mission_id=%(mission)s
                where command_id=%(command)s and status='authorized'
                and (mission_id is null or mission_id=%(mission)s)
                and payload_json->'mission_binding'=%(marker)s::jsonb returning command_id""",
                {"mission":mission_id,"command":command_id,"marker":json.dumps(marker,allow_nan=False)})
            if cursor.fetchone()!=(command_id,):raise ValueError("core_task_mission_link_unproven")
            _ceo_command_guard(cursor,worker_lease)
        return {"success":True,"status":"core_task_canonical_mission_linked","mission_id":mission_id,"command_id":command_id},200
    except Exception as exc:
        return {"success":False,"status":"core_task_binding_unknown","reconciliation_required":True,
                "retry_permitted":False,"error_type":type(exc).__name__},503


def reconcile_core_worker_result(binding_id, work_item_id, *, worker_lease, database_url=None,connect_factory=None):
    """Consume only existing producer-bound canonical lifecycle evidence."""
    from modules.charlie.executive_store import (_ceo_command_guard,_ceo_core_task_locked,
        verify_ceo_core_command_cursor,_ceo_core_retained_progress)
    from modules.charlie.email_store import transaction
    try:
        with transaction(database_url=database_url,connect_factory=connect_factory,read_only=False) as cursor:
            _ceo_command_guard(cursor,worker_lease)
            row,task,digest=_ceo_core_task_locked(cursor,binding_id,work_item_id)
            evidence=row[11];command_id=evidence.get("ceo_core_command_id");mission_id=evidence.get("ceo_core_mission_id")
            current=verify_ceo_core_command_cursor(cursor,mission_id,command_id,phase="reconcile")
            if current.get("allowed") is not True:
                if current.get("reconciliation_required") is True:
                    return {"success":False,"status":"core_current_authority_unknown","verified_outcome":False,
                        "reconciliation_required":True,"retry_permitted":False,"mission_id":mission_id,"command_id":command_id},503
                return {"success":True,"status":"waiting_authority","verified_outcome":False,
                    "next_action":current.get("status","current_authority_unavailable"),"mission_id":mission_id,
                    "command_id":command_id},200
            cursor.execute("select status,metadata_json from public.charlie_missions where mission_id=%(id)s",{"id":mission_id})
            mission=cursor.fetchone(); metadata=mission[1] if mission and isinstance(mission[1],dict) else {}
            lifecycle=metadata.get("mission_lifecycle") if isinstance(metadata.get("mission_lifecycle"),dict) else {}
            complete=(lifecycle.get("handover_status")=="VALID_HANDOVER"
                and lifecycle.get("lifecycle_state")=="BUSINESS_COMPLETE" and lifecycle.get("business_complete") is True
                and lifecycle.get("mission_id")==mission_id and lifecycle.get("remaining_acceptance_rows")==[]
                and lifecycle.get("terminal_can_close_business") is False)
            if complete:
                cursor.execute("""select event_id,metadata_json from public.charlie_mission_events
                    where mission_id=%(mission)s and event_type='outcome_handover_recorded'
                    and metadata_json->>'handover_id'=%(handover)s order by created_at asc limit 2""",
                    {"mission":mission_id,"handover":lifecycle.get("handover_id")})
                proof=cursor.fetchall()
                if len(proof)!=1 or proof[0][1]!=lifecycle:
                    return {"success":True,"status":"waiting_canonical_outcome","verified_outcome":False,
                        "next_action":"producer_bound_outcome_handover_unproven","mission_id":mission_id,"command_id":command_id},200
                result={"status":"business_complete","mission_id":mission_id,"outcome_evidence_id":proof[0][0],
                        "handover_digest":lifecycle["handover_digest"]}
                cursor.execute("""update public.charlie_admin_work_items set status='done',worker_result=%(result)s::jsonb,
                    evidence=evidence||%(evidence)s::jsonb,next_action='Verified canonical domain outcome closed.',updated_at=clock_timestamp()
                    where binding_id=%(binding)s and work_item_id=%(work)s and worker_run_id=%(command)s returning work_item_id""",
                    {"binding":binding_id,"work":work_item_id,"command":command_id,"result":json.dumps(result),
                     "evidence":json.dumps({"business_completed":True,"outcome_evidence_id":proof[0][0]})})
                if cursor.fetchone()!=(work_item_id,):raise ValueError("core_outcome_work_commit_unproven")
                cursor.execute("""update public.charlie_control_commands set status='succeeded',result_json=%(result)s::jsonb,
                    completed_at=clock_timestamp() where command_id=%(id)s and status in ('authorized','running','succeeded')
                    returning command_id""",{"id":command_id,"result":json.dumps(result)})
                if cursor.fetchone()!=(command_id,):raise ValueError("core_outcome_command_commit_unproven")
                _ceo_command_guard(cursor,worker_lease)
                return {"success":True,"status":"business_complete","verified_outcome":True,
                    "mission_id":mission_id,"command_id":command_id,"outcome_evidence_id":proof[0][0],"next_action":""},200
            hold=lifecycle.get("hold") if isinstance(lifecycle.get("hold"),dict) else {}
            progress=_ceo_core_retained_progress(metadata,mission_id,command_id) or {}
            next_action=hold.get("next_safe_action") or progress.get("next_action") or lifecycle.get("next_safe_stage") or "Await governed CORE execution and producer-bound domain verification."
            cursor.execute("""update public.charlie_admin_work_items set status='waiting_external',
                next_action=%(next)s,updated_at=clock_timestamp()
                where binding_id=%(binding)s and work_item_id=%(work)s and worker_run_id=%(command)s
                and status<>'done' returning work_item_id""", {"binding":binding_id,"work":work_item_id,
                "command":command_id,"next":str(next_action)[:1000]})
            if row[4]!="done" and cursor.fetchone()!=(work_item_id,):raise ValueError("core_accountable_wait_commit_unproven")
            _ceo_command_guard(cursor,worker_lease)
            return {**progress,"success":True,"status":progress.get("status","waiting_domain_outcome"),"verified_outcome":False,
                "mission_id":mission_id,"command_id":command_id,"technical_status":mission[0] if mission else "unknown",
                "next_action":str(next_action)[:1000]},200
    except Exception as exc:
        return {"success":False,"status":"core_result_reconciliation_unknown","reconciliation_required":True,
            "retry_permitted":False,"error_type":type(exc).__name__},503



def mark_core_worker_queued(binding_id, work_item_id, mission_id, *, worker_lease, command_id,
        database_url=None, connect_factory=None):
    from modules.charlie.email_store import transaction
    from modules.charlie.executive_store import _ceo_command_guard,verify_ceo_core_command_cursor
    with transaction(database_url=database_url,connect_factory=connect_factory,read_only=False) as cursor:
        _ceo_command_guard(cursor,worker_lease)
        verified=verify_ceo_core_command_cursor(cursor,mission_id,command_id,phase="dispatch")
        if verified.get("allowed") is not True:raise ValueError("core_queue_authority_unproven")
        cursor.execute("select status from public.charlie_missions where mission_id=%(id)s",{"id":mission_id})
        if cursor.fetchone() not in (("new",),("in_progress",),("pr_ready",),("release_approved",),("merged",),("deployed",),("done",)):
            raise ValueError("core_queue_transition_unproven")
        cursor.execute("""update public.charlie_admin_work_items
            set evidence=evidence||'{"ceo_core_dispatch_linked":true}'::jsonb,updated_at=clock_timestamp()
            where binding_id=%(binding)s and work_item_id=%(work)s and worker_run_id=%(command)s
            returning work_item_id""",{"binding":binding_id,"work":work_item_id,"command":command_id})
        if cursor.fetchone()!=(work_item_id,):raise ValueError("core_queue_link_commit_unproven")
        _ceo_command_guard(cursor,worker_lease)


class _EmailFeedbackRefusal(Exception):
    def __init__(self, status, code=409, **safe):
        self.result = {"success": False, "status": status, **safe}
        self.code = code


def _email_feedback_identity(binding_id, chat_id, telegram_message_id, work_item_id, expected_version):
    if (not isinstance(binding_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,159}", binding_id)
            or not isinstance(chat_id, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", chat_id)
            or type(telegram_message_id) not in (str, int)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", str(telegram_message_id))
            or not isinstance(work_item_id, str) or not isinstance(expected_version, str)
            or bool(work_item_id) != bool(expected_version)
            or (work_item_id and (not WORK_ID.fullmatch(work_item_id)
                or not re.fullmatch(r"[A-F0-9]{12}", expected_version)))):
        raise _EmailFeedbackRefusal("email_feedback_identity_required", 400)
    return {"binding": binding_id, "chat": chat_id, "telegram": str(telegram_message_id)}


def _email_feedback_cursor(cursor, identity, work_item_id, expected_version, *, write=False):
    from modules.charlie.email_store import email_feedback_items, email_feedback_version
    cursor.execute("""select b.binding_id,t.thread_id,b.telegram_chat_id
        from public.charlie_owner_bindings b
        join public.charlie_conversation_threads t on t.binding_id=b.binding_id and t.status='active'
        where b.binding_id=%(binding)s and b.telegram_chat_id=%(chat)s and b.status='active'"""
        + (" for update of b,t" if write else ""), identity)
    owner = cursor.fetchone()
    if not owner or owner[0] != identity["binding"] or owner[2] != identity["chat"]:
        raise _EmailFeedbackRefusal("email_feedback_owner_not_current", 403)
    params = {**identity, "thread": owner[1]}
    cursor.execute("""select payload_json->'email_items',payload_json->'delivery_receipt'
        from public.charlie_notification_outbox
        where status='sent' and event_type in ('private_email_admin','private_email_brief')
          and channel='telegram' and recipient_key='owner'
          and payload_json ? 'email_items'
          and payload_json->'email_items' <> '[]'::jsonb
          and payload_json->>'binding_id'=%(binding)s and payload_json->>'chat_id'=%(chat)s
          and payload_json#>>'{delivery_receipt,telegram_message_id}'=%(telegram)s
        union all
        select metadata_json->'email_items',metadata_json->'delivery_receipt'
        from public.charlie_conversation_messages
        where thread_id=%(thread)s and role='charlie' and telegram_message_id=%(telegram)s
          and metadata_json ? 'email_items'
          and metadata_json->'email_items' <> '[]'::jsonb
        limit 3""", params)
    origins = cursor.fetchall()
    if not origins:
        raise _EmailFeedbackRefusal("email_feedback_not_target", 404)
    if len(origins) >= 3:
        raise _EmailFeedbackRefusal("email_feedback_origin_ambiguous")
    descriptors = {}
    canonical_origin = None
    for raw_items, receipt in origins:
        if (not isinstance(receipt, dict)
                or set(receipt) != {"telegram_message_id", "telegram_chat_id", "telegram_date"}
                or type(receipt.get("telegram_message_id")) is not int
                or str(receipt["telegram_message_id"]) != identity["telegram"]
                or type(receipt.get("telegram_chat_id")) not in (str, int)
                or str(receipt["telegram_chat_id"]) != identity["chat"]
                or type(receipt.get("telegram_date")) is not int or receipt["telegram_date"] <= 0):
            raise _EmailFeedbackRefusal("email_feedback_delivery_unverified")
        try:
            items = email_feedback_items(raw_items)
        except Exception:
            raise _EmailFeedbackRefusal("email_feedback_descriptor_invalid") from None
        if not items:
            raise _EmailFeedbackRefusal("email_feedback_descriptor_invalid")
        origin = (items, {**receipt, "telegram_chat_id": identity["chat"]})
        if canonical_origin is not None and canonical_origin != origin:
            raise _EmailFeedbackRefusal("email_feedback_origin_ambiguous")
        canonical_origin = origin
        for item in items:
            descriptors[(item["work_item_id"], item["source_sha256"], item["version"])] = item
    candidates = list(descriptors.values())
    if work_item_id:
        selected = [x for x in candidates if x["work_item_id"] == work_item_id]
        if len(selected) != 1:
            raise _EmailFeedbackRefusal("email_feedback_ambiguous", email_items=candidates)
        descriptor = selected[0]
        if descriptor["version"] != expected_version:
            raise _EmailFeedbackRefusal("email_feedback_stale")
    elif len(candidates) == 1:
        descriptor = candidates[0]
    else:
        raise _EmailFeedbackRefusal("email_feedback_ambiguous", email_items=candidates)
    if write:
        # Match the connector's source-before-AWI lock order. Reading the AWI
        # identity here does not lock it; the final query locks it only after s.
        cursor.execute("""select s.source_sha256 from public.charlie_email_sources s
            join public.charlie_admin_work_items w
              on s.binding_id=w.binding_id and s.work_item_id=w.work_item_id
            join public.charlie_conversation_messages m on m.message_id=w.source_message_id
            where s.binding_id=%(binding)s and s.work_item_id=%(work)s and s.status='assessed'
              and s.mailbox='charlnieuwendyk@gmail.com' and w.assigned_agent='charlie-admin'
              and m.thread_id=%(thread)s and m.role='tool' and m.metadata_json->>'source'='gmail'
              and m.metadata_json->>'mailbox'=s.mailbox and m.metadata_json->>'thread_id'=s.thread_id
            for update of s""", {**params, "work": descriptor["work_item_id"]})
        if cursor.fetchone() != (descriptor["source_sha256"],):
            raise _EmailFeedbackRefusal("email_feedback_stale")
    cursor.execute("""select w.work_item_id,w.status,w.updated_at,w.worker_run_id,
            w.next_action,w.due_at,s.source_sha256,s.assessment,w.title
        from public.charlie_admin_work_items w
        join public.charlie_email_sources s on s.binding_id=w.binding_id and s.work_item_id=w.work_item_id
        join public.charlie_conversation_messages m on m.message_id=w.source_message_id
        where w.binding_id=%(binding)s and w.work_item_id=%(work)s and w.assigned_agent='charlie-admin'
          and s.status='assessed' and s.mailbox='charlnieuwendyk@gmail.com'
          and m.thread_id=%(thread)s and m.role='tool' and m.metadata_json->>'source'='gmail'
          and m.metadata_json->>'mailbox'=s.mailbox and m.metadata_json->>'thread_id'=s.thread_id"""
        + (" for update of w" if write else ""), {**params, "work": descriptor["work_item_id"]})
    row = cursor.fetchone()
    if (not row or row[0] != descriptor["work_item_id"] or row[6] != descriptor["source_sha256"]
            or email_feedback_version(identity["binding"], row[0], row[6], row[1], row[2], row[3]) != descriptor["version"]):
        raise _EmailFeedbackRefusal("email_feedback_stale")
    assessment = row[7] if isinstance(row[7], dict) else {}
    presentation = assessment.get("presentation")
    retained = isinstance(presentation, dict) and presentation.get("version") == "email_presentation_v1"
    def display(key, fallback):
        value = presentation.get(key) if retained else None
        return value if isinstance(value, str) and value else (key.title() + " not provided" if retained else fallback)
    item = {"work_item_id": row[0], "status": row[1], "source_sha256": row[6],
        "version": descriptor["version"], "title": str(row[8] or "")[:500],
        "sender": display("sender", "Sender not retained"),
        "subject": display("subject", "Subject not retained"),
        "summary": str(assessment.get("summary") or "")[:2000],
        "next_action": str(assessment.get("next_action") or row[4] or "")[:1000],
        "due_at": row[5].isoformat() if hasattr(row[5], "isoformat") else row[5]}
    if not write:
        feedback = project_email_owner_feedback(cursor, identity["binding"], [row[0]])
        if row[0] in feedback:
            item["owner_feedback"] = feedback[row[0]]
    return {"success": True, "status": "email_feedback_resolved", "item": item,
            "email_items": [dict(descriptor)]}, owner[1]


def resolve_email_feedback(binding_id, chat_id, telegram_message_id, *, work_item_id="", expected_version="",
                           database_url=None, connect_factory=None):
    """Resolve only an actual delivered email card; never infer a target from text."""
    try:
        identity = _email_feedback_identity(binding_id, chat_id, telegram_message_id, work_item_id, expected_version)
    except _EmailFeedbackRefusal as exc:
        return exc.result, exc.code
    try:
        from modules.charlie.email_store import transaction
        with transaction(database_url=database_url, connect_factory=connect_factory,
                         read_only=True, repeatable_read=True) as cursor:
            result, _thread = _email_feedback_cursor(cursor, identity, work_item_id, expected_version)
    except _EmailFeedbackRefusal as exc:
        return exc.result, exc.code
    except Exception:
        return {"success": False, "status": "email_feedback_unavailable"}, 503
    return result, 200


def record_email_feedback(binding_id, chat_id, telegram_message_id, *, work_item_id, expected_version,
                          owner_message_id, kind, note="", database_url=None, connect_factory=None):
    """Append one owner assertion; no work/email/provider completion is implied."""
    try:
        identity = _email_feedback_identity(binding_id, chat_id, telegram_message_id, work_item_id, expected_version)
        if (not work_item_id or not isinstance(owner_message_id, str)
                or not re.fullmatch(r"MSG-[A-F0-9]{20}", owner_message_id)
                or not isinstance(kind, str) or kind not in {"useful", "irrelevant", "note"} or not isinstance(note, str)
                or len(note) > 1200 or "\x00" in note or (kind == "note" and not note.strip())
                or (kind != "note" and note)):
            raise _EmailFeedbackRefusal("email_feedback_assertion_required", 400)
    except _EmailFeedbackRefusal as exc:
        return exc.result, exc.code
    try:
        from modules.charlie.email_store import transaction
        with transaction(database_url=database_url, connect_factory=connect_factory,
                         read_only=False, repeatable_read=True) as cursor:
            result, thread = _email_feedback_cursor(cursor, identity, work_item_id, expected_version, write=True)
            if result["item"]["status"] in {"done", "cancelled"}:
                raise _EmailFeedbackRefusal("email_feedback_terminal_item")
            cursor.execute("""select message_id from public.charlie_conversation_messages
                where message_id=%(message)s and thread_id=%(thread)s and role='owner'""",
                {"message": owner_message_id, "thread": thread})
            if cursor.fetchone() != (owner_message_id,):
                raise _EmailFeedbackRefusal("email_feedback_owner_message_required", 403)
            descriptor = result["email_items"][0]
            args = {"work_item_id": work_item_id, "source_sha256": descriptor["source_sha256"],
                    "version": expected_version, "kind": kind, "note": note}
            intent_id = stable_id("INT", "email_feedback", binding_id, owner_message_id, work_item_id)
            cursor.execute("""insert into public.charlie_owner_intents
                (intent_id,thread_id,owner_message_id,intent_type,confidence,args_json,risk_flags_json,status,completed_at)
                values (%(id)s,%(thread)s,%(message)s,'email_owner_feedback_v1',1,%(args)s::jsonb,'[]'::jsonb,'executed',now())
                on conflict(intent_id) do nothing returning intent_id""",
                {"id": intent_id, "thread": thread, "message": owner_message_id,
                 "args": json.dumps(args, ensure_ascii=False, allow_nan=False)})
            created = cursor.fetchone() is not None
            cursor.execute("""select thread_id,owner_message_id,intent_type,args_json,status
                from public.charlie_owner_intents where intent_id=%(id)s""", {"id": intent_id})
            saved = cursor.fetchone()
            if saved != (thread, owner_message_id, "email_owner_feedback_v1", args, "executed"):
                raise _EmailFeedbackRefusal("email_feedback_identity_conflict")
            result.update(status="email_feedback_recorded" if created else "email_feedback_already_recorded",
                          feedback_intent_id=intent_id, created=created, kind=kind,
                          work_status_changed=False, business_completed=False, email_action_performed=False)
    except _EmailFeedbackRefusal as exc:
        return exc.result, exc.code
    except Exception:
        return {"success": False, "status": "email_feedback_outcome_unknown",
                "reconciliation_required": True, "retry_permitted": False}, 503
    return result, 201 if created else 200


def _email_ids(values):
    if (not isinstance(values, list) or not values or len(values) > 1000
            or any(not isinstance(v, str) or not 1 <= len(v) <= 256 for v in values)
            or len(set(values)) != len(values)):
        raise ValueError("email_material_message_ids_invalid")
    return sorted(values)


def email_assessment_baseline(cursor, binding_id, source_message_id, thread_id, *, before=None):
    """Read immutable, producer-matched source history, never the mutable latest SHA."""
    cursor.execute("""select e.execution_id,e.idempotency_key,e.intent_id,e.args_json,e.result_json,
            e.completed_at,i.args_json,i.status
        from public.charlie_tool_executions e
        join public.charlie_owner_intents i on i.intent_id=e.intent_id
        join public.charlie_conversation_messages m on m.message_id=%(source)s and m.role='tool'
        join public.charlie_conversation_threads t on t.thread_id=m.thread_id
            and t.thread_id=i.thread_id and t.binding_id=%(binding)s and t.status='active'
        join public.charlie_owner_bindings b on b.binding_id=t.binding_id and b.status='active'
        where i.intent_type='email_admin_reconcile' and i.status='executed'
          and i.owner_message_id is null and i.args_json->>'source_message_id'=m.message_id
          and i.args_json->>'standing_scope'='gmail_readonly_admin'
          and m.metadata_json->>'source'='gmail' and m.metadata_json->>'mailbox'=%(mailbox)s
          and m.metadata_json->>'thread_id'=%(thread)s
          and e.tool_name='agent.charlie-admin.email_admin_readonly' and e.status='succeeded'
          and e.completed_at is not null and (%(before)s::timestamptz is null or e.completed_at<=%(before)s)
        order by e.completed_at desc,e.execution_id desc limit 2""",
        {"source":source_message_id,"binding":binding_id,"mailbox":"charlnieuwendyk@gmail.com",
         "thread":thread_id,"before":before})
    rows = cursor.fetchall()
    if (not rows or len(rows)>2 or any(len(row)!=8 for row in rows)
            or (len(rows)==2 and rows[0][5]==rows[1][5])):
        return None
    row = rows[0]
    if len(row) != 8:
        return None
    execution, key, intent, args, packet, completed, selected, status = row
    if not isinstance(args, dict) or not isinstance(packet, dict) or not isinstance(selected, dict):
        return None
    source_sha = selected.get("source_sha256")
    if (not isinstance(source_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha)
            or intent != stable_id("INT", source_message_id, source_sha)
            or execution != stable_id("TOOL", intent, "email_admin") or key != execution
            or status != "executed" or not hasattr(completed, "tzinfo") or completed.tzinfo is None
            or (before is not None and completed>before)
            or selected != {"standing_scope":"gmail_readonly_admin","source_message_id":source_message_id,
                            "thread_id":thread_id,"source_sha256":source_sha}
            or set(args) not in ({"mailbox","thread_id","message_ids"},
                                 {"mailbox","thread_id","message_ids","email_material"})
            or args.get("mailbox") != "charlnieuwendyk@gmail.com" or args.get("thread_id") != thread_id
            or packet.get("success") is not True
            or (packet.get("agent") or {}).get("agent_id") != "charlie-admin"
            or (packet.get("agent") or {}).get("evidence_sufficient") is not True
            or packet.get("sources") != [{"mailbox":"charlnieuwendyk@gmail.com",
                                         "thread_id":thread_id,"sha256":source_sha}]):
        return None
    try:
        ids = _email_ids(args["message_ids"])
    except ValueError:
        return None
    assessment = packet.get("assessment") or {}
    evidence = assessment.get("evidence_message_ids")
    if (not isinstance(evidence, list) or not evidence or len(set(evidence)) != len(evidence)
            or any(mid not in ids for mid in evidence)):
        return None
    return {"execution_id":execution,"completed_at":completed,"source_sha256":source_sha,
            "message_ids":ids,"material":args.get("email_material"),"packet":packet}


def _email_done_reopen_evidence(cursor, binding_id, source_message_id, snapshot, packet, *, current_done_version=None):
    from datetime import datetime, timezone
    # Only the exact already-locked done row can establish the current terminal epoch.
    if not isinstance(current_done_version,datetime) or current_done_version.tzinfo is None:
        return None
    assessment = packet.get("assessment") or {}
    if assessment.get("disposition") not in {"action_needed", "waiting_external"}:
        return None
    work_id = stable_id("AWI", source_message_id)
    cursor.execute("""select e.execution_id,e.idempotency_key,e.intent_id,e.args_json,e.result_json,
            e.completed_at,i.owner_message_id,i.args_json,i.status,i.risk_flags_json
        from public.charlie_tool_executions e
        join public.charlie_owner_intents i on i.intent_id=e.intent_id
        join public.charlie_conversation_messages om on om.message_id=i.owner_message_id
            and om.thread_id=i.thread_id and om.role='owner'
        join public.charlie_conversation_messages sm on sm.message_id=%(source)s and sm.thread_id=i.thread_id
            and sm.role='tool' and sm.metadata_json->>'source'='gmail'
            and sm.metadata_json->>'mailbox'='charlnieuwendyk@gmail.com'
            and sm.metadata_json->>'thread_id'=%(thread)s
        join public.charlie_conversation_threads t on t.thread_id=i.thread_id
            and t.binding_id=%(binding)s and t.status='active'
        join public.charlie_owner_bindings b on b.binding_id=t.binding_id and b.status='active'
        where i.intent_type='complete_admin_work_item' and i.status='planned'
          and i.args_json->>'work_item_id'=%(work)s and i.risk_flags_json='[]'::jsonb
          and e.tool_name='admin_work_complete' and e.status='succeeded' and e.completed_at is not null
        order by e.completed_at desc,e.execution_id desc limit 2""",
        {"source":source_message_id,"binding":binding_id,"thread":snapshot["thread_id"],"work":work_id})
    rows = cursor.fetchall()
    if (not rows or len(rows)>2 or any(len(row)!=10 for row in rows)
            or (len(rows)==2 and rows[0][5]==rows[1][5])):
        return None
    execution,key,intent,args,result,finished,owner_message,selected,status,risks=rows[0]
    expected_args={"work_item_id":work_id}
    if (args != expected_args or selected != expected_args or status != "planned" or risks != []
            or intent != stable_id("INTENT",owner_message,"complete_admin_work_item",json.dumps(selected,sort_keys=True))
            or key != stable_id("TOOLKEY",intent,"admin_work_complete") or execution != stable_id("EXEC",key)
            or not isinstance(result,dict) or result.get("success") is not True
            or result.get("status") != "work_item_completed"):
        return None
    item=result.get("work_item") or {}
    if (item.get("work_item_id")!=work_id or item.get("status")!="done"
            or ("binding_id" in item and item["binding_id"]!=binding_id)):
        return None
    try:
        closed=datetime.fromisoformat(item["updated_at"].replace("Z","+00:00"))
        if (closed.tzinfo is None or finished.tzinfo is None or finished<closed
                or closed!=current_done_version or closed.isoformat()!=item["updated_at"]):
            return None
        baseline=email_assessment_baseline(cursor,binding_id,source_message_id,snapshot["thread_id"],before=closed)
        if baseline is None:
            return None
        evidence=set(assessment["evidence_message_ids"])
        new=[m["message_id"] for m in snapshot["messages"] if m["message_id"] not in baseline["message_ids"]
             and m.get("outbound") is False and m["message_id"] in evidence
             and type(m.get("internal_date")) is int
             and datetime.fromtimestamp(m["internal_date"]/1000,timezone.utc)>closed]
    except (KeyError,TypeError,ValueError,OverflowError,AttributeError):
        return None
    if not new:
        return None
    return {"version":"email_done_reopen_evidence_v1","completion_execution_id":execution,
            "closed_source_execution_id":baseline["execution_id"],"closed_source_sha256":baseline["source_sha256"],
            "new_source_sha256":snapshot["source_sha256"],"new_message_ids":sorted(new),
            "assessment_only":True,"business_completed":False}
