"""Durable private work ledger for the first CHARLIE Admin release."""

from __future__ import annotations

import json
import re
import uuid

from modules.charlie.mission_store import _connect, _database_url
from modules.charlie.private_store import stable_id


OPEN_STATUSES = ("open", "in_progress", "waiting_owner", "waiting_external")
WORK_ID = re.compile(r"AWI-[A-F0-9]{20}\Z")
ITEM_COLUMNS = "work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at,worker_result,evidence,worker_run_id"


def create_work_item(binding_id, source_message_id, title, *, details="", assigned_agent="charlie",
                     next_action="", due_at=None, database_url=None, connect_factory=None):
    binding_id = str(binding_id or "").strip()
    source_message_id = str(source_message_id or "").strip()
    title = str(title or "").strip()[:500]
    if not binding_id or not source_message_id or not title:
        return {"success": False, "status": "work_item_fields_required"}, 400
    work_item_id = stable_id("AWI", source_message_id)
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    insert into public.charlie_admin_work_items
                        (work_item_id,binding_id,source_message_id,title,details,assigned_agent,next_action,due_at)
                    select %(id)s,%(binding)s,%(source)s,%(title)s,%(details)s,%(agent)s,%(next)s,%(due)s
                    from public.charlie_conversation_messages m
                    join public.charlie_conversation_threads t on t.thread_id=m.thread_id
                    where m.message_id=%(source)s and t.binding_id=%(binding)s and m.role='owner'
                    on conflict (source_message_id) do nothing
                    returning work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at
                """, {
                    "id": work_item_id, "binding": binding_id, "source": source_message_id,
                    "title": title, "details": str(details or "")[:4000],
                    "agent": str(assigned_agent or "charlie")[:100],
                    "next": str(next_action or "")[:1000], "due": due_at,
                })
                row = cursor.fetchone()
                created = bool(row)
                if not row:
                    cursor.execute("""
                        select work_item_id,binding_id,title,details,status,assigned_agent,next_action,due_at,created_at,updated_at
                        from public.charlie_admin_work_items
                        where source_message_id=%(source)s and binding_id=%(binding)s
                    """, {"source": source_message_id, "binding": binding_id})
                    row = cursor.fetchone()
    except Exception as exc:
        return {"success": False, "status": "work_item_create_failed", "error_type": type(exc).__name__}, 503
    if not row:
        return {"success": False, "status": "work_item_source_collision"}, 409
    item = _item(row)
    item["created"] = created
    return {"success": True, "status": "work_item_created" if created else "work_item_already_recorded",
            "work_item": item}, 201 if created else 200


def list_work_items(binding_id, *, include_closed=False, limit=20, database_url=None, connect_factory=None):
    binding_id = str(binding_id or "").strip()
    if not binding_id:
        return {"success": False, "status": "owner_binding_required", "items": []}, 400
    limit = max(1, min(int(limit or 20), 100))
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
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


def get_work_item(binding_id, work_item_id, *, database_url=None, connect_factory=None):
    if not binding_id or not WORK_ID.fullmatch(str(work_item_id or "")):
        return {"success": False, "status": "exact_work_item_id_required"}, 400
    try:
        with _connect(_database_url(database_url), connect_factory) as connection:
            with connection.cursor() as cursor:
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
