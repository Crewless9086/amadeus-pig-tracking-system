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
        assigned_agent = ADMIN_TASK_AGENT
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
    return {"success": True, "status": "work_item_created" if created else "work_item_already_recorded",
            "work_item": item}, 201 if created else 200


@contextmanager
def _work_read_cursor(database_url, connect_factory, read_bounded):
    if read_bounded:
        from modules.charlie.email_store import transaction
        with transaction(database_url=database_url, connect_factory=connect_factory, read_only=True) as cursor:
            yield cursor
    else:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                yield cursor


def list_work_items(binding_id, *, include_closed=False, limit=20, database_url=None, connect_factory=None,
                    read_bounded=False):
    binding_id = str(binding_id or "").strip()
    if not binding_id:
        return {"success": False, "status": "owner_binding_required", "items": []}, 400
    if type(read_bounded) is not bool:
        return {"success": False, "status": "admin_read_bounds_invalid", "items": []}, 400
    limit = max(1, min(int(limit or 20), 100))
    try:
        with _work_read_cursor(database_url, connect_factory, read_bounded) as cursor:
                cursor.execute("""
                    select work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at,worker_result,evidence,worker_run_id
                    from public.charlie_admin_work_items
                    where binding_id=%(binding)s
                      and (%(closed)s or status in ('open','in_progress','waiting_owner','waiting_external'))
                    order by case when due_at is null then 1 else 0 end, due_at asc, updated_at desc
                    limit %(limit)s
                """, {"binding": binding_id, "closed": bool(include_closed), "limit": limit})
                rows = cursor.fetchall()
    except Exception as exc:
        return {"success": False, "status": "work_item_list_failed", "error_type": type(exc).__name__, "items": []}, 503
    items = [_item(row) for row in rows]
    return {"success": True, "status": "work_items_ready", "items": items,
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


def get_work_item(binding_id, work_item_id, *, database_url=None, connect_factory=None, read_bounded=False):
    if not binding_id or not WORK_ID.fullmatch(str(work_item_id or "")):
        return {"success": False, "status": "exact_work_item_id_required"}, 400
    if type(read_bounded) is not bool:
        return {"success": False, "status": "admin_read_bounds_invalid"}, 400
    try:
        with _work_read_cursor(database_url, connect_factory, read_bounded) as cursor:
                cursor.execute(f"select {ITEM_COLUMNS} from public.charlie_admin_work_items "
                               "where binding_id=%(binding)s and work_item_id=%(id)s",
                               {"binding": binding_id, "id": work_item_id})
                row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "work_item_read_failed", "error_type": type(exc).__name__}, 503
    if not row:
        return {"success": False, "status": "work_item_not_found"}, 404
    return {"success": True, "status": "work_item_ready", "work_item": _item(row)}, 200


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
            status=case when charlie_admin_work_items.status in ('done','cancelled')
                then charlie_admin_work_items.status else excluded.status end,
            details=excluded.details,next_action=excluded.next_action,due_at=excluded.due_at,
            worker_result=excluded.worker_result,evidence=excluded.evidence,
            worker_run_id=excluded.worker_run_id,updated_at=now()
        where charlie_admin_work_items.binding_id=excluded.binding_id
            and charlie_admin_work_items.assigned_agent='charlie-admin'
        returning work_item_id""", {"work": work_id, "binding": binding_id,
            "source": source_message_id, "mailbox": MAILBOX, "scope": SCOPE, "lease": lease_id,
            "thread": snapshot["thread_id"], "title": assessment["title"], "details": assessment["summary"],
            "status": status, "next": assessment["next_action"], "due": assessment["due_at"],
            "result": json.dumps(packet, ensure_ascii=False, allow_nan=False),
            "evidence": json.dumps({"source": packet["sources"], "assessment_only": True,
                                    "business_completed": False}, ensure_ascii=False, allow_nan=False),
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


def _summary(items, *, include_closed=False):
    if not items:
        return "You have no CHARLIE work items recorded." if include_closed else "You have no open CHARLIE work items recorded."
    lines = [f"{item['work_item_id']} | {item['status']} | {item['title']}" for item in items[:20]]
    return ("Retained CHARLIE work:\n" if include_closed else "Open CHARLIE work:\n") + "\n".join(lines)
