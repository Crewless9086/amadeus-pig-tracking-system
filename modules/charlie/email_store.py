"""Private connector custody and transactional links into CHARLIE's existing ledger."""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Timer

from modules.charlie.gmail_client import MAILBOX, SCOPE, GmailError
from modules.charlie.mission_store import _connect, _database_url
from modules.charlie.private_store import stable_id

DATABASE_CA = Path(__file__).resolve().parents[2] / "deploy/certs/supabase-provider-prod-ca-2021.crt"
DATABASE_CA_SHA256 = "700723581420dd1ac98fd7e9ac529f0ef210eadcaf87fc868a3ad7d114c2f3b7"


def _connection_target(database_url):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    fields = conninfo_to_dict(_database_url(database_url))
    disposable = (database_url is not None and fields.get("host") in {"localhost", "127.0.0.1"}
        and fields.get("dbname") == "charlie_phase_two_test" and fields.get("port") not in (None, "5432"))
    if disposable:
        return _database_url(database_url), fields, True
    if not fields.get("host") or not fields.get("dbname") or not fields.get("user"):
        raise GmailError("gmail_database_target_missing")
    if hashlib.sha256(DATABASE_CA.read_bytes()).hexdigest() != DATABASE_CA_SHA256:
        raise GmailError("gmail_database_ca_changed")
    return make_conninfo(_database_url(database_url), sslmode="verify-full",
        sslrootcert=str(DATABASE_CA), connect_timeout=3), fields, False


@contextmanager
def transaction(*, database_url=None, connect_factory=None, read_only=False, repeatable_read=False,
                transaction_managed=False, managed_scope=None):
    """Client-bounded first SQL, then effective transaction-local minima.

    Supabase's transaction pooler can ignore startup options. Every connection
    establishes and verifies these bounds inside its own transaction instead.
    No session-wide/default configuration changes, no network work under locks.
    """
    if type(transaction_managed) is not bool or (not transaction_managed and managed_scope is not None):
        raise GmailError("gmail_managed_scope_invalid")
    if transaction_managed:
        # Explicit source-owned borrowing. This branch performs no acquisition,
        # SET, timer or finalization; the existing outer utility owns all of it.
        keys = {"connection", "cursor", "backend_pid", "target", "effective_caps_ms", "guard"}
        if (read_only is not True or type(repeatable_read) is not bool
                or not isinstance(managed_scope, dict) or set(managed_scope) != keys
                or not callable(connect_factory) or not callable(managed_scope.get("guard"))):
            raise GmailError("gmail_managed_scope_invalid")
        connection, cursor = managed_scope["connection"], managed_scope["cursor"]
        target, caps, pid = managed_scope["target"], managed_scope["effective_caps_ms"], managed_scope["backend_pid"]
        if (connection is None or cursor is None or getattr(cursor, "connection", None) is not connection
                or getattr(connect_factory, "owned_connection", None) is not connection
                or getattr(connect_factory, "nonfinalizing", None) is not True
                or type(pid) is not int or pid < 1
                or not isinstance(target, dict) or set(target) != {"host", "dbname", "port", "user"}
                or any(not isinstance(target.get(key), str) or not target[key] for key in ("host", "dbname", "user"))
                or type(target.get("port")) is not int or not 1 <= target["port"] <= 65535
                or not isinstance(caps, (tuple, list)) or len(caps) != 3
                or any(type(value) not in (int, float) or not 0 < value <= maximum for value, maximum in zip(caps, (3000, 1000, 10000)))):
            raise GmailError("gmail_managed_scope_invalid")
        if (getattr(connection, "autocommit", None) is not False or getattr(connection, "closed", True)
                or connection.info.host != target["host"] or connection.info.dbname != target["dbname"]
                or connection.info.port != target["port"] or connection.info.user != target["user"]):
            raise GmailError("gmail_managed_connection_mismatch")
        params = connection.info.get_parameters()
        if (not connection.pgconn.ssl_in_use or params.get("sslmode") != "verify-full"
                or params.get("sslrootcert") != str(DATABASE_CA) or managed_scope["guard"]() is not True):
            raise GmailError("gmail_managed_connection_mismatch")
        cursor.execute("""select pg_backend_pid(),current_setting('transaction_read_only'),
            current_setting('transaction_isolation'),
            extract(epoch from current_setting('statement_timeout')::interval)*1000,
            extract(epoch from current_setting('lock_timeout')::interval)*1000,
            extract(epoch from current_setting('idle_in_transaction_session_timeout')::interval)*1000""")
        actual = cursor.fetchone()
        if (not isinstance(actual, (tuple, list)) or len(actual) != 6 or actual[0] != pid
                or actual[1:3] != ("on", "repeatable read") and list(actual[1:3]) != ["on", "repeatable read"]
                or any(type(value) is bool or not 0 < float(value) <= maximum for value, maximum in zip(actual[3:], caps))):
            raise GmailError("gmail_managed_bounds_mismatch")
        yield cursor
        return
    if type(repeatable_read) is not bool:
        raise GmailError("gmail_database_repeatable_read_invalid")
    target, fields, disposable = _connection_target(database_url)
    with _connect(target, connect_factory) as connection:
        params = connection.info.get_parameters()
        if (connection.info.dbname != fields["dbname"] or connection.info.host != fields["host"]
                or connection.autocommit or (not disposable and (not connection.pgconn.ssl_in_use
                    or params.get("sslmode") != "verify-full" or params.get("sslrootcert") != str(DATABASE_CA)))):
            raise GmailError("gmail_database_connection_identity_mismatch")
        expired = Event()
        def cancel():
            expired.set()
            try:
                connection.cancel_safe(timeout=1)
            except Exception:
                pass
            finally:
                connection.close()
        timer = Timer(3, cancel)
        timer.daemon = True
        timer.start()
        try:
            with connection.cursor() as cursor:
                cursor.execute("set transaction " + ("isolation level repeatable read " if repeatable_read else "")
                    + ("read only" if read_only else "read write"))
                cursor.execute("""select pg_backend_pid(),
                    current_setting('statement_timeout')::interval,
                    current_setting('lock_timeout')::interval,
                    current_setting('idle_in_transaction_session_timeout')::interval""")
                pid, statement, lock, idle = cursor.fetchone()
                values = [min(int(value.total_seconds() * 1000), cap) if value.total_seconds() > 0 else cap
                          for value, cap in zip((statement, lock, idle), (3000, 1000, 10000))]
                cursor.execute("""select set_config('statement_timeout',%s,true),
                    set_config('lock_timeout',%s,true),
                    set_config('idle_in_transaction_session_timeout',%s,true)""", tuple(str(v) for v in values))
                cursor.execute("""select pg_backend_pid(),
                    extract(epoch from current_setting('statement_timeout')::interval)*1000,
                    extract(epoch from current_setting('lock_timeout')::interval)*1000,
                    extract(epoch from current_setting('idle_in_transaction_session_timeout')::interval)*1000""")
                actual = cursor.fetchone()
                if expired.is_set() or actual[0] != pid or [int(v) for v in actual[1:]] != values:
                    raise GmailError("gmail_database_bootstrap_unverified")
                timer.cancel()
                timer.join()
                if expired.is_set():
                    raise GmailError("gmail_database_bootstrap_expired")
                yield cursor
        finally:
            timer.cancel()
            timer.join()


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def config_digest(config):
    # Binds start and callback without placing any secret in a database row.
    return hashlib.sha256(_json([config.client_id, config.redirect_uri,
        hashlib.sha256(config.encryption_key.encode()).hexdigest()]).encode()).hexdigest()


def store_authorization(binding_id, session_sha256, config, pending, **db):
    with transaction(**db) as cursor:
        cursor.execute("""insert into app_private.charlie_gmail_oauth_states
            (state_sha256,binding_id,session_sha256,config_sha256,verifier_ciphertext,expires_at)
            select %s,binding_id,%s,%s,%s,now()+interval '10 minutes'
            from public.charlie_owner_bindings where binding_id=%s and status='active'
            returning state_sha256""", (pending["state_sha256"], session_sha256, config_digest(config),
                pending["verifier_ciphertext"], binding_id))
        if not cursor.fetchone():
            raise GmailError("gmail_owner_binding_inactive")


def consume_authorization(state, session_sha256, config, **db):
    if not isinstance(state, str) or not 32 <= len(state) <= 256:
        raise GmailError("gmail_oauth_state_invalid")
    digest = hashlib.sha256(state.encode()).hexdigest()
    with transaction(**db) as cursor:
        cursor.execute("""update app_private.charlie_gmail_oauth_states s set consumed_at=now()
            from public.charlie_owner_bindings b
            where s.state_sha256=%s and s.session_sha256=%s and s.config_sha256=%s
              and s.consumed_at is null and s.expires_at>now()
              and b.binding_id=s.binding_id and b.status='active'
            returning s.binding_id,s.verifier_ciphertext""", (digest, session_sha256, config_digest(config)))
        row = cursor.fetchone()
        if not row:
            raise GmailError("gmail_oauth_state_expired_or_consumed")
    return row


def save_connection(binding_id, config, grant, **db):
    if grant.get("mailbox") != MAILBOX or grant.get("scope") != SCOPE:
        raise GmailError("gmail_mailbox_identity_mismatch")
    with transaction(**db) as cursor:
        cursor.execute("""insert into app_private.charlie_gmail_connections
            (binding_id,mailbox,client_id_sha256,refresh_ciphertext,scope)
            select binding_id,%s,%s,%s,%s from public.charlie_owner_bindings
            where binding_id=%s and status='active'
            on conflict(binding_id) do update set refresh_ciphertext=excluded.refresh_ciphertext,
                client_id_sha256=excluded.client_id_sha256,status='connected',last_error_code='',
                next_cycle_at=now(),updated_at=now()
            where charlie_gmail_connections.lease_id is null
                or charlie_gmail_connections.lease_until<now()
            returning binding_id""", (MAILBOX, hashlib.sha256(config.client_id.encode()).hexdigest(),
                grant["refresh_ciphertext"], SCOPE, binding_id))
        if not cursor.fetchone():
            raise GmailError("gmail_connector_busy_or_owner_inactive")


def claim_cycle(binding_id, config, *, worker_instance="", source_commit="", **db):
    lease = uuid.uuid4().hex
    with transaction(**db) as cursor:
        cursor.execute("""update app_private.charlie_gmail_connections c
            set lease_id=%s,lease_until=now()+interval '10 minutes',last_started_at=now(),
                last_worker_instance=%s,last_source_commit=%s,updated_at=now()
            from public.charlie_owner_bindings b
            where c.binding_id=%s and c.status='connected' and c.next_cycle_at<=now()
              and c.client_id_sha256=%s and c.mailbox=%s and c.scope=%s
              and (c.lease_id is null or c.lease_until<now())
              and b.binding_id=c.binding_id and b.status='active'
            returning c.refresh_ciphertext,c.checkpoint,b.telegram_chat_id""",
            (lease, worker_instance, source_commit, binding_id, hashlib.sha256(config.client_id.encode()).hexdigest(), MAILBOX, SCOPE))
        row = cursor.fetchone()
    if not row:
        return None
    return {"lease_id": lease, "refresh_ciphertext": row[0], "checkpoint": row[1], "chat_id": row[2]}


def _require_lease(cursor, binding_id, lease_id):
    cursor.execute("""select c.binding_id from app_private.charlie_gmail_connections c
        join public.charlie_owner_bindings b on b.binding_id=c.binding_id
        where c.binding_id=%s and c.lease_id=%s and c.lease_until>clock_timestamp()
          and c.status='connected' and b.status='active' for update of c for share of b""", (binding_id, lease_id))
    if not cursor.fetchone():
        raise GmailError("gmail_cycle_lease_lost")


def finish_page(binding_id, lease_id, page, *, refresh_ciphertext=None, **db):
    """All source identities and coverage advance in ONE transaction, or neither."""
    with transaction(**db) as cursor:
        _require_lease(cursor, binding_id, lease_id)
        for source in page["threads"]:
            cursor.execute("""insert into public.charlie_email_sources
                (binding_id,mailbox,thread_id,latest_message_id,latest_message_at,source_sha256,message_ids)
                values (%s,%s,%s,%s,%s,%s,%s::jsonb)
                on conflict(binding_id,mailbox,thread_id) do update set
                    status=case when charlie_email_sources.source_sha256=excluded.source_sha256
                        then charlie_email_sources.status else 'pending' end,
                    hold_reason=case when charlie_email_sources.source_sha256=excluded.source_sha256
                        then charlie_email_sources.hold_reason else '' end,
                    latest_message_id=excluded.latest_message_id,latest_message_at=excluded.latest_message_at,source_sha256=excluded.source_sha256,
                    message_ids=(select coalesce(jsonb_agg(v order by v), '[]'::jsonb) from
                        (select distinct v from jsonb_array_elements(charlie_email_sources.message_ids || excluded.message_ids) v) ids),
                    last_observed_at=now(),updated_at=now()""",
                (binding_id, MAILBOX, source["thread_id"], source["latest_message_id"],
                 datetime.fromtimestamp(source["messages"][-1]["internal_date"]/1000, timezone.utc), source["source_sha256"],
                 _json([m["message_id"] for m in source["messages"]])))
        if page.get("deferred"):
            cursor.execute("""insert into public.charlie_email_sources(binding_id,mailbox,thread_id)
                select %s,%s,thread_id from unnest(%s::text[]) source(thread_id)
                on conflict(binding_id,mailbox,thread_id) do update
                set status='pending',updated_at=now()""", (binding_id, MAILBOX, page["deferred"]))
        for held in page["held"]:
            cursor.execute("""insert into public.charlie_email_sources(binding_id,mailbox,thread_id,status,hold_reason)
                values (%s,%s,%s,'held',%s) on conflict(binding_id,mailbox,thread_id) do update
                set status='held',hold_reason=excluded.hold_reason,last_observed_at=now(),updated_at=now()""",
                (binding_id, MAILBOX, held["thread_id"], held["reason"]))
        cursor.execute("""update app_private.charlie_gmail_connections set checkpoint=%s::jsonb,
            last_coverage=%s::jsonb,refresh_ciphertext=coalesce(%s,refresh_ciphertext),updated_at=now()
            where binding_id=%s and lease_id=%s""", (_json(page["checkpoint"]), _json(page["coverage"]),
                refresh_ciphertext, binding_id, lease_id))


def pending_threads(binding_id, lease_id, **db):
    with transaction(**db) as cursor:
        _require_lease(cursor, binding_id, lease_id)
        cursor.execute("""select thread_id from public.charlie_email_sources
            where binding_id=%s and status in ('pending','held')
            order by case status when 'pending' then 0 else 1 end,
                case when status='pending' then latest_message_at end desc nulls last,
                updated_at,thread_id limit 3""", (binding_id,))
        return [row[0] for row in cursor.fetchall()]


def finish_cycle(binding_id, lease_id, *, error_code="", reconnect=False, **db):
    with transaction(**db) as cursor:
        _require_lease(cursor, binding_id, lease_id)
        cursor.execute("""select c.last_coverage,count(s.thread_id) filter(where s.status='pending'),
            count(s.thread_id) filter(where s.status='held'),count(s.thread_id) filter(where s.status='assessed')
            from app_private.charlie_gmail_connections c left join public.charlie_email_sources s on s.binding_id=c.binding_id
            where c.binding_id=%s group by c.last_coverage""", (binding_id,))
        coverage, pending, held, assessed = cursor.fetchone()
        coverage = dict(coverage or {})
        coverage.update(pending_threads=pending, held_threads=held, assessed_threads=assessed,
            scope_complete=coverage.get("scope_complete") is True and pending == 0 and held == 0 and not error_code)
        if (pending or held) and coverage.get("remaining") == "caught_up_to_history_checkpoint":
            coverage["remaining"] = "assessment_backlog_after_provider_checkpoint"
        cursor.execute("""update app_private.charlie_gmail_connections set
            lease_id=null,lease_until=null,next_cycle_at=now()+interval '10 minutes',
            last_completed_at=case when %s='' then now() else last_completed_at end,
            last_error_code=%s,status=case when %s then 'reconnect_required' else status end,
            last_coverage=%s::jsonb,updated_at=now()
            where binding_id=%s and lease_id=%s and lease_until>clock_timestamp()
            returning last_coverage""", (error_code, error_code, reconnect, _json(coverage), binding_id, lease_id))
        row = cursor.fetchone()
        if not row:
            raise GmailError("gmail_cycle_lease_lost")
    return row[0]


def save_rotated_refresh(binding_id, lease_id, ciphertext, **db):
    with transaction(**db) as cursor:
        _require_lease(cursor, binding_id, lease_id)
        cursor.execute("""update app_private.charlie_gmail_connections set refresh_ciphertext=%s,
            updated_at=now() where binding_id=%s""", (ciphertext, binding_id))


def hold_thread(binding_id, lease_id, thread_id, reason, **db):
    with transaction(**db) as cursor:
        _require_lease(cursor, binding_id, lease_id)
        cursor.execute("""update public.charlie_email_sources set status='held',hold_reason=%s,
            updated_at=now() where binding_id=%s and mailbox=%s and thread_id=%s""",
            (reason, binding_id, MAILBOX, thread_id))


def save_assessment(binding_id, lease_id, snapshot, packet, **db):
    """Source event + same task + immutable agent evidence, atomically under cycle lease."""
    if (packet.get("success") is not True or (packet.get("agent") or {}).get("agent_id") != "charlie-admin"
            or (packet.get("agent") or {}).get("evidence_sufficient") is not True
            or snapshot.get("mailbox") != MAILBOX):
        raise GmailError("gmail_agent_evidence_required")
    from modules.agents.charlie_admin import validate_assessment
    from modules.charlie.email_sync import message_fingerprint
    if snapshot.get("source_sha256") != message_fingerprint(snapshot.get("messages")):
        raise GmailError("gmail_source_fingerprint_changed")
    sources = packet.get("sources") or []
    if (len(sources) != 1 or sources[0].get("mailbox") != MAILBOX
            or sources[0].get("thread_id") != snapshot["thread_id"]
            or sources[0].get("sha256") != snapshot["source_sha256"]):
        raise GmailError("gmail_agent_source_changed")
    assessment = validate_assessment(packet["assessment"], snapshot)
    source_id = stable_id("MSG", "gmail", binding_id, MAILBOX, snapshot["thread_id"])
    work_id = stable_id("AWI", source_id)
    intent_id = stable_id("INT", source_id, snapshot["source_sha256"])
    execution_id = stable_id("TOOL", intent_id, "email_admin")
    with transaction(**db) as cursor:
        _require_lease(cursor, binding_id, lease_id)
        cursor.execute("""select status,source_sha256,work_item_id from public.charlie_email_sources
            where binding_id=%s and mailbox=%s and thread_id=%s for update""",
            (binding_id, MAILBOX, snapshot["thread_id"]))
        previous = cursor.fetchone()
        if not previous:
            raise GmailError("gmail_source_not_retained")
        if previous[0] == 'assessed' and previous[1] == snapshot["source_sha256"]:
            return {"status": "source_already_assessed", "work_item_id": previous[2]}
        cursor.execute("""select thread_id from public.charlie_conversation_threads
            where binding_id=%s and status='active'""", (binding_id,))
        row = cursor.fetchone()
        if not row:
            raise GmailError("gmail_owner_conversation_required")
        conversation_id = row[0]
        cursor.execute("""insert into public.charlie_conversation_messages
            (message_id,thread_id,role,content,metadata_json)
            values (%s,%s,'tool',%s,%s::jsonb) on conflict(message_id) do nothing""",
            (source_id, conversation_id, "Gmail source: " + MAILBOX + "/" + snapshot["thread_id"],
             _json({"source": "gmail", "mailbox": MAILBOX, "thread_id": snapshot["thread_id"]})))
        cursor.execute("""insert into public.charlie_owner_intents
            (intent_id,thread_id,owner_message_id,intent_type,confidence,args_json,status,completed_at)
            values (%s,%s,null,'email_admin_reconcile',%s,%s::jsonb,'executed',now())
            on conflict(intent_id) do nothing""", (intent_id, conversation_id, assessment["confidence"],
            _json({"standing_scope": "gmail_readonly_admin", "source_message_id": source_id,
                   "thread_id": snapshot["thread_id"], "source_sha256": snapshot["source_sha256"]})))
        cursor.execute("""insert into public.charlie_tool_executions
            (execution_id,intent_id,idempotency_key,tool_name,authority_tier,status,args_json,result_json,completed_at)
            values (%s,%s,%s,'agent.charlie-admin.email_admin_readonly','read_only','succeeded',%s::jsonb,%s::jsonb,now())
            on conflict(idempotency_key) do nothing returning execution_id""",
            (execution_id, intent_id, execution_id,
             _json({"mailbox": MAILBOX, "thread_id": snapshot["thread_id"],
                    "message_ids": [m["message_id"] for m in snapshot["messages"]]}), _json(packet)))
        new_evidence = cursor.fetchone() is not None
        needs_item = assessment["disposition"] != "informational" or previous[2] is not None
        if needs_item:
            from modules.charlie.admin_work import retain_email_assessment
            retain_email_assessment(cursor, binding_id, source_id, lease_id, snapshot, packet)
        cursor.execute("""update public.charlie_email_sources set latest_message_id=%s,latest_message_at=%s,source_sha256=%s,
            message_ids=(select coalesce(jsonb_agg(v order by v),'[]'::jsonb) from
                (select distinct v from jsonb_array_elements(message_ids || %s::jsonb) v) ids),
            status='assessed',hold_reason='',assessment=%s::jsonb,work_item_id=%s,
            last_observed_at=now(),last_assessed_at=now(),updated_at=now()
            where binding_id=%s and mailbox=%s and thread_id=%s""",
            (snapshot["latest_message_id"], datetime.fromtimestamp(snapshot["messages"][-1]["internal_date"]/1000, timezone.utc),
             snapshot["source_sha256"], _json([m["message_id"] for m in snapshot["messages"]]),
             _json(assessment), work_id if needs_item else None, binding_id, MAILBOX, snapshot["thread_id"]))
        if assessment["urgent"] and new_evidence:
            _queue(cursor, binding_id, stable_id("EMAILURGENT", intent_id),
                "CHARLIE email attention\n" + assessment["title"] + "\n" + assessment["summary"]
                + "\nSuggested next step: " + assessment["next_action"] + "\n" + work_id + "\n" + snapshot["gmail_url"],
                "private_email_admin")
        _require_lease(cursor, binding_id, lease_id)
    return {"status": "email_assessment_retained", "work_item_id": work_id if needs_item else None}


def _queue(cursor, binding_id, key, text, event_type):
    cursor.execute("""insert into public.charlie_notification_outbox
        (outbox_id,idempotency_key,channel,recipient_key,event_type,payload_json)
        select %s,%s,'telegram','owner',%s,
            jsonb_build_object('private_text',%s::text,'chat_id',telegram_chat_id,'binding_id',binding_id)
        from public.charlie_owner_bindings where binding_id=%s and status='active'
        on conflict(idempotency_key) do nothing""", (key, key, event_type, text, binding_id))


def email_brief(binding_id, **db):
    with transaction(read_only=True, **db) as cursor:
        cursor.execute("""select status,last_started_at,last_completed_at,next_cycle_at,last_error_code,last_coverage
            from app_private.charlie_gmail_connections c where binding_id=%s
              and exists(select 1 from public.charlie_owner_bindings b where b.binding_id=c.binding_id and b.status='active')""", (binding_id,))
        connection = cursor.fetchone()
        if not connection:
            return {"success": False, "status": "gmail_not_connected",
                "summary": "Your Gmail read-only connector is not connected yet."}
        cursor.execute("""select status,count(*) from public.charlie_email_sources
            where binding_id=%s group by status""", (binding_id,))
        counts = dict(cursor.fetchall())
        cursor.execute("""select w.work_item_id,w.title,w.status,w.next_action,s.thread_id,w.due_at
            from public.charlie_email_sources s join public.charlie_admin_work_items w on w.work_item_id=s.work_item_id
            where s.binding_id=%s and w.status not in ('done','cancelled')
            order by w.due_at nulls last,w.updated_at desc limit 5""", (binding_id,))
        items = [{"work_item_id": r[0], "title": r[1], "status": r[2], "next_action": r[3],
            "source_url": "https://mail.google.com/mail/u/" + MAILBOX + "/#all/" + r[4],
            "due_at": str(r[5]) if r[5] else None} for r in cursor.fetchall()]
        cursor.execute("""select count(*) from public.charlie_email_sources s
            join public.charlie_admin_work_items w on w.work_item_id=s.work_item_id
            where s.binding_id=%s and w.status not in ('done','cancelled')""", (binding_id,))
        total = cursor.fetchone()[0]
        cursor.execute("""select count(*) from public.charlie_notification_outbox
            where event_type in ('private_email_admin','private_email_brief')
              and status in ('sending','failed','dead_letter') and payload_json->>'binding_id'=%s""", (binding_id,))
        delivery_held = cursor.fetchone()[0]
    lines = [f"Gmail Admin: {MAILBOX} | {connection[0]}",
        f"Threads assessed: {counts.get('assessed', 0)}; pending: {counts.get('pending', 0)}; held: {counts.get('held', 0)}.",
        "Coverage: " + str((connection[5] or {}).get("remaining") or "initial scan not started"),
        f"Open work: {total} (showing {len(items)})."]
    lines.extend(f"{i['work_item_id']} | {i['status']} | {i['title'][:100]}\nNext: {i['next_action'][:160]}"
        + (f"\nDue: {i['due_at']}" if i['due_at'] else "") + f"\n{i['source_url']}" for i in items)
    if total > len(items):
        lines.append(f"{total-len(items)} more items remain in your retained work list.")
    if delivery_held:
        lines.append(f"Delivery uncertain/held: {delivery_held}; no automatic resend of uncertain messages.")
    if connection[4]:
        lines.append("Connector issue: " + connection[4])
    return {"success": True, "status": "email_admin_brief_ready", "summary": "\n".join(lines),
        "mailbox": MAILBOX, "source_counts": counts, "items": items, "open_total": total, "delivery_held": delivery_held,
        "last_started_at": str(connection[1]) if connection[1] else None,
        "last_completed_at": str(connection[2]) if connection[2] else None,
        "next_cycle_at": str(connection[3]), "coverage": connection[5]}


def queue_morning_brief(binding_id, day, text, **db):
    with transaction(**db) as cursor:
        _queue(cursor, binding_id, stable_id("EMAILBRIEF", binding_id, str(day)), text, "private_email_brief")


def queue_reconnect_notice(binding_id, link, **db):
    with transaction(**db) as cursor:
        cursor.execute("""select refresh_ciphertext from app_private.charlie_gmail_connections
            where binding_id=%s and status='reconnect_required' for share""", (binding_id,))
        row = cursor.fetchone()
        if row:
            ciphertext_digest = hashlib.sha256(row[0].encode()).hexdigest()
            _queue(cursor, binding_id, stable_id("EMAILHEALTH", binding_id, ciphertext_digest),
                "CHARLIE Gmail connection needs renewed Google consent. Mailbox changes remain disabled. "
                "Open this owner-authenticated link; Google returns directly to CHARLIE, with no URL or token to paste:\n" + link,
                "private_email_admin")


def owner_binding_active(binding_id, chat_id, **db):
    with transaction(read_only=True, **db) as cursor:
        cursor.execute("""select exists(select 1 from public.charlie_owner_bindings
            where binding_id=%s and telegram_chat_id=%s and status='active')""", (binding_id, str(chat_id)))
        return cursor.fetchone()[0] is True
