"""Private connector custody and transactional links into CHARLIE's existing ledger."""

from __future__ import annotations

import hashlib
import json
import re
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


def _email_one_line(value, limit):
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", str(value or ""))
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    excerpt = text[:limit - 1].rstrip()
    sentence = max(excerpt.rfind(mark) for mark in (". ", "! ", "? "))
    word = excerpt.rfind(" ")
    if sentence >= limit // 2:
        excerpt = excerpt[:sentence + 1]
    elif word >= limit * .7:
        excerpt = excerpt[:word]
    return excerpt.rstrip() + "…"


def email_feedback_version(binding_id, work_item_id, source_sha256, status, updated_at, worker_run_id):
    """Six ordered exact strings; datetime uses isoformat(), None uses empty string.

    Compact UTF-8 JSON, ensure_ascii=False and allow_nan=False; first twelve
    uppercase SHA256 hex characters. No timezone/string normalization occurs.
    This is a stale-presentation token, never authorization.
    """
    parts = [binding_id, work_item_id, source_sha256, status, updated_at, worker_run_id]
    values = [value.isoformat() if isinstance(value, datetime) else "" if value is None else str(value)
              for value in parts]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, allow_nan=False,
        separators=(",", ":")).encode("utf-8")).hexdigest()[:12].upper()


def email_feedback_items(items):
    """Validate/copy only the bounded source/version descriptors, not mail text."""
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > 5:
        raise ValueError("email_feedback_items_invalid")
    result, seen = [], set()
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"work_item_id", "source_sha256", "version"}
                or not isinstance(item["work_item_id"], str)
                or not re.fullmatch(r"AWI-[0-9A-F]{20}", item["work_item_id"])
                or item["work_item_id"] in seen or not isinstance(item["source_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["source_sha256"])
                or not isinstance(item["version"], str) or not re.fullmatch(r"[0-9A-F]{12}", item["version"])):
            raise ValueError("email_feedback_items_invalid")
        seen.add(item["work_item_id"])
        result.append({key: item[key] for key in ("work_item_id", "source_sha256", "version")})
    return result


def email_feedback_keyboard(items):
    descriptors = email_feedback_items(items)
    if not descriptors:
        return None
    rows = []
    for number, item in enumerate(descriptors, 1):
        row = []
        buttons = (("details", "Details"), ("useful", "Useful"),
                   ("irrelevant", "Not relevant"), ("note", "Add feedback")) if len(descriptors) == 1 else (
                   ("details", f"{number} Details"), ("note", f"{number} Feedback"))
        for action, label in buttons:
            callback = f"ef:{item['work_item_id']}:{item['version']}:{action}"
            if len(callback.encode("utf-8")) > 64:
                raise ValueError("email_feedback_callback_too_long")
            row.append({"text": label, "callback_data": callback})
        rows.extend([row[:2], row[2:]] if len(descriptors) == 1 else [row])
    return {"inline_keyboard": rows}


def _email_presentation(snapshot):
    latest = next((message for message in snapshot["messages"]
                   if message["message_id"] == snapshot["latest_message_id"]), None)
    if latest is None:
        raise GmailError("gmail_presentation_source_missing")
    return {"version": "email_presentation_v1", "sender": _email_one_line(latest.get("from"), 160),
            "subject": _email_one_line(latest.get("subject"), 240),
            "message_id": latest["message_id"]}


def render_email_card(item, *, compact=False):
    """Plain source-grounded display; no appended source URL, internal ID or effects."""
    if not isinstance(item, dict) or type(compact) is not bool:
        raise ValueError("email_card_invalid")
    sender_limit, subject_limit, summary_limit, next_limit = (80, 100, 160, 100) if compact else (160, 240, 600, 400)
    if compact and item.get("owner_feedback"):
        # Reserve the annotation inside the existing compact card budget.
        summary_limit, next_limit = 100, 50
    lines = ["EMAIL", "From: " + _email_one_line(item.get("sender") or "Sender not retained", sender_limit),
             "Subject: " + _email_one_line(item.get("subject") or "Subject not retained", subject_limit), "",
             "Summary: " + _email_one_line(item.get("summary") or "No summary retained", summary_limit), "",
             "Suggested next step: " + _email_one_line(item.get("next_action") or "No suggested next step retained", next_limit)]
    if item.get("due_at"):
        lines.append("Due: " + _email_one_line(item["due_at"], 60))
    if item.get("owner_feedback"):
        from modules.charlie.admin_work import email_owner_feedback_lines
        feedback_lines = email_owner_feedback_lines([item["owner_feedback"]], limit=1 if compact else 3)
        if compact:
            lines.append("Your feedback (assessment): " + _email_one_line(feedback_lines[0], 80))
        else:
            lines.extend(["", *feedback_lines])
    text = "\n".join(lines)
    if len(text) > 3900:
        raise ValueError("email_card_budget_exceeded")
    return text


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
    from modules.charlie.email_sync import message_fingerprint
    with transaction(**db) as cursor:
        _require_lease(cursor, binding_id, lease_id)
        for source in page["threads"]:
            if source.get("source_sha256") != message_fingerprint(source.get("messages")):
                raise GmailError("gmail_source_fingerprint_changed")
            presentation = _email_presentation(source)
            cursor.execute("""insert into public.charlie_email_sources
                (binding_id,mailbox,thread_id,latest_message_id,latest_message_at,source_sha256,message_ids,assessment)
                values (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb)
                on conflict(binding_id,mailbox,thread_id) do update set
                    status=case when charlie_email_sources.source_sha256=excluded.source_sha256
                        then charlie_email_sources.status else 'pending' end,
                    hold_reason=case when charlie_email_sources.source_sha256=excluded.source_sha256
                        then charlie_email_sources.hold_reason else '' end,
                    assessment=case when charlie_email_sources.source_sha256=excluded.source_sha256
                        and charlie_email_sources.status='assessed'
                        then coalesce(charlie_email_sources.assessment,'{}'::jsonb)
                            || jsonb_build_object('presentation',excluded.assessment->'presentation')
                        else charlie_email_sources.assessment end,
                    latest_message_id=excluded.latest_message_id,latest_message_at=excluded.latest_message_at,source_sha256=excluded.source_sha256,
                    message_ids=(select coalesce(jsonb_agg(v order by v), '[]'::jsonb) from
                        (select distinct v from jsonb_array_elements(charlie_email_sources.message_ids || excluded.message_ids) v) ids),
                    last_observed_at=now(),updated_at=now()""",
                (binding_id, MAILBOX, source["thread_id"], source["latest_message_id"],
                 datetime.fromtimestamp(source["messages"][-1]["internal_date"]/1000, timezone.utc), source["source_sha256"],
                 _json([m["message_id"] for m in source["messages"]]), _json({"presentation": presentation})))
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
    presentation = _email_presentation(snapshot)
    retained_assessment = dict(assessment, presentation=presentation)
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
        from modules.charlie.admin_work import email_assessment_baseline
        baseline=email_assessment_baseline(cursor,binding_id,source_id,snapshot["thread_id"])
        cursor.execute("""insert into public.charlie_conversation_messages
            (message_id,thread_id,role,content,metadata_json)
            values (%s,%s,'tool',%s,%s::jsonb) on conflict(message_id) do nothing returning message_id""",
            (source_id, conversation_id, "Gmail source: " + MAILBOX + "/" + snapshot["thread_id"],
             _json({"source": "gmail", "mailbox": MAILBOX, "thread_id": snapshot["thread_id"]})))
        new_source=cursor.fetchone() is not None
        material=_email_material(binding_id,work_id,snapshot,assessment,baseline,new_source=new_source)
        retained_assessment["email_material"]=material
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
                    "message_ids": [m["message_id"] for m in snapshot["messages"]],
                    "email_material":material}), _json(packet)))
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
              _json(retained_assessment), work_id if needs_item else None, binding_id, MAILBOX, snapshot["thread_id"]))
        if assessment["urgent"] and new_evidence:
            _queue_email_item(cursor,binding_id,work_id)
        _require_lease(cursor, binding_id, lease_id)
    return {"status": "email_assessment_retained", "work_item_id": work_id if needs_item else None}


def _queue(cursor, binding_id, key, text, event_type, *, email_items=None, notification=None):
    descriptors = email_feedback_items(email_items)
    markup = email_feedback_keyboard(descriptors)
    cursor.execute("""insert into public.charlie_notification_outbox
        (outbox_id,idempotency_key,channel,recipient_key,event_type,payload_json)
        select %s,%s,'telegram','owner',%s,
            jsonb_build_object('private_text',%s::text,'chat_id',telegram_chat_id,'binding_id',binding_id,
                'email_items',%s::jsonb,'reply_markup',%s::jsonb,'email_notification',%s::jsonb)
        from public.charlie_owner_bindings where binding_id=%s and status='active'
        on conflict(idempotency_key) do update set
            payload_json=charlie_notification_outbox.payload_json || excluded.payload_json
        where charlie_notification_outbox.payload_json#>>'{email_notification,version}'='email_notification_v1'
          and charlie_notification_outbox.payload_json#>>'{email_notification,kind}'='action'
          and charlie_notification_outbox.payload_json->>'binding_id'=excluded.payload_json->>'binding_id'
          and (charlie_notification_outbox.status='pending' and charlie_notification_outbox.attempt_count=0
            or (charlie_notification_outbox.status='failed'
                and charlie_notification_outbox.payload_json#>'{delivery_outcome,known_not_sent}'='true'::jsonb
                and charlie_notification_outbox.payload_json#>'{delivery_outcome,uncertain}'='false'::jsonb
                and charlie_notification_outbox.payload_json#>>'{delivery_outcome,claim_id}'=
                    charlie_notification_outbox.payload_json#>>'{delivery_claim,claim_id}'
                and charlie_notification_outbox.payload_json#>'{delivery_outcome,attempt}'=
                    to_jsonb(charlie_notification_outbox.attempt_count)))""",
        (key,key,event_type,str(text)[:3900],_json(descriptors),_json(markup),_json(notification or {}),binding_id))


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
        cursor.execute("""select w.work_item_id,w.title,w.status,w.next_action,s.thread_id,w.due_at,
                s.source_sha256,s.assessment,w.updated_at,w.worker_run_id
            from public.charlie_email_sources s join public.charlie_admin_work_items w
              on w.work_item_id=s.work_item_id and w.binding_id=s.binding_id
            where s.binding_id=%s and s.status='assessed' and w.status not in ('done','cancelled')
            order by w.due_at nulls last,w.updated_at desc limit 5""", (binding_id,))
        item_rows = cursor.fetchall()
        from modules.charlie.admin_work import project_email_owner_feedback
        feedback = project_email_owner_feedback(cursor, binding_id, [row[0] for row in item_rows])
        items, descriptors = [], []
        for row in item_rows:
            assessment = row[7] if isinstance(row[7], dict) else {}
            presentation = assessment.get("presentation")
            retained = isinstance(presentation, dict) and presentation.get("version") == "email_presentation_v1"
            item = {"work_item_id": row[0], "title": row[1], "status": row[2], "next_action": row[3],
                "source_url": "https://mail.google.com/mail/u/" + MAILBOX + "/#all/" + row[4],
                "due_at": str(row[5]) if row[5] else None, "source_sha256": row[6],
                "summary": assessment.get("summary") if isinstance(assessment.get("summary"), str) else "No summary retained",
                "sender": (presentation.get("sender") or "Sender not provided") if retained else "Sender not retained",
                "subject": (presentation.get("subject") or "Subject not provided") if retained else "Subject not retained",
                "updated_at": row[8].isoformat() if isinstance(row[8], datetime) else row[8],
                "worker_run_id": row[9]}
            version = email_feedback_version(binding_id, row[0], row[6], row[2], row[8], row[9])
            item["version"] = version
            if row[0] in feedback and feedback[row[0]]["source_sha256"] == row[6]:
                item["owner_feedback"] = feedback[row[0]]
            items.append(item)
            if (isinstance(row[0], str) and re.fullmatch(r"AWI-[0-9A-F]{20}", row[0])
                    and isinstance(row[6], str) and re.fullmatch(r"[0-9a-f]{64}", row[6])):
                descriptors.append({"work_item_id": row[0], "source_sha256": row[6], "version": version})
        if len(descriptors) != len(items):
            descriptors = []  # Never put a feedback number against a different displayed item.
        descriptors = email_feedback_items(descriptors)
        cursor.execute("""select count(*),count(*) filter (where s.status='assessed') from public.charlie_email_sources s
            join public.charlie_admin_work_items w on w.work_item_id=s.work_item_id and w.binding_id=s.binding_id
            where s.binding_id=%s and w.status not in ('done','cancelled')""", (binding_id,))
        total, assessed_total = cursor.fetchone()
        unassessed_total = total - assessed_total
        cursor.execute("""select count(*) from public.charlie_notification_outbox
            where event_type in ('private_email_admin','private_email_brief')
              and status in ('sending','failed','dead_letter') and payload_json->>'binding_id'=%s""", (binding_id,))
        delivery_held = cursor.fetchone()[0]
    lines = [f"EMAIL DIGEST\nMailbox: {MAILBOX}\nStatus: " + _email_one_line(connection[0], 40),
        f"Threads assessed: {counts.get('assessed', 0)}; pending: {counts.get('pending', 0)}; held: {counts.get('held', 0)}.",
        "Coverage: " + _email_one_line((connection[5] or {}).get("remaining") or "initial scan not started", 180),
        f"Open work: {total}; assessed: {assessed_total} (showing {len(items)})."]
    last_success=_email_one_line(connection[2].isoformat() if isinstance(connection[2],datetime)
        else str(connection[2]) if connection[2] else "unknown",40)
    stale=bool(connection[0]!='connected' or connection[4] or connection[2] is None
        or connection[1] is None or connection[2]<connection[1])
    lines.insert(1,"Retained data"+(" may be stale" if stale else "")+"; last successful refresh: "+
        last_success+". This read does not refresh Gmail.")
    if connection[4]:
        lines.insert(2,"Connector issue: "+_email_one_line(connection[4],80))
    material_proven=all(isinstance(row[7],dict) and
        (row[7].get("email_material") or {}).get("version")=="email_material_v1" for row in item_rows)
    if not material_proven:
        lines.append("Automatic repeats are held when new-message provenance is incomplete; retained work stays open.")
    for number, item in enumerate(items, 1):
        lines.append(render_email_card(item, compact=True).replace("EMAIL\n", f"EMAIL {number}\n", 1))
    if assessed_total > len(items):
        lines.append(f"{assessed_total-len(items)} more items remain in your assessed email work list.")
    if unassessed_total:
        lines.append(f"{unassessed_total} retained email {'item awaits' if unassessed_total == 1 else 'items await'} an updated assessment.")
    if delivery_held:
        lines.append(f"Delivery uncertain/held: {delivery_held}; no automatic resend of uncertain messages.")
    text = "\n\n".join(lines)
    if len(text) > 3900:
        raise ValueError("email_digest_budget_exceeded")
    return {"success": True, "status": "email_admin_brief_ready", "summary": text,
        "retained_data":True,"freshness_claimed":False,
        "mailbox": MAILBOX, "source_counts": counts, "items": items, "open_total": total,
        "owner_feedback": [item["owner_feedback"] for item in items if "owner_feedback" in item],
        "assessed_open_total": assessed_total, "unassessed_open_total": unassessed_total, "delivery_held": delivery_held,
        "email_items": descriptors, "reply_markup": email_feedback_keyboard(descriptors),
        "last_started_at": str(connection[1]) if connection[1] else None,
        "last_completed_at": str(connection[2]) if connection[2] else None,
        "next_cycle_at": str(connection[3]), "coverage": connection[5]}


def queue_morning_brief(binding_id, day, text, *, email_items=None, **db):
    """Caller text is not freshness. Queue only canonical unseen material, atomically."""
    with transaction(**db) as cursor:
        state=_email_connection_state(cursor,binding_id,lock=True)
        if not state or not state['current']:
            return {"queued":0,"status":"email_scheduled_source_not_current"}
        cursor.execute("""select w.work_item_id from public.charlie_email_sources s
            join public.charlie_admin_work_items w on w.work_item_id=s.work_item_id and w.binding_id=s.binding_id
            join public.charlie_conversation_messages sm on sm.message_id=w.source_message_id and sm.role='tool'
              and sm.metadata_json->>'source'='gmail' and sm.metadata_json->>'mailbox'=s.mailbox
              and sm.metadata_json->>'thread_id'=s.thread_id
            join public.charlie_conversation_threads st on st.thread_id=sm.thread_id
              and st.binding_id=s.binding_id and st.status='active'
            where s.binding_id=%s and s.mailbox=%s and s.status='assessed'
              and w.assigned_agent='charlie-admin' and w.status in ('open','waiting_owner','waiting_external','in_progress')
              and s.assessment#>'{email_material,eligible}'='true'::jsonb
              and s.assessment#>>'{email_material,version}'='email_material_v1'
              and not ("""+EMAIL_IRRELEVANT_SQL+""")
              and not exists(select 1 from public.charlie_notification_outbox o
                where o.idempotency_key=s.assessment#>>'{email_material,key}'
                  and (o.status not in ('pending','failed')
                    or (o.status='pending' and o.attempt_count<>0)
                    or (o.status='failed' and not coalesce(
                      o.payload_json#>'{delivery_outcome,known_not_sent}'='true'::jsonb
                      and o.payload_json#>'{delivery_outcome,uncertain}'='false'::jsonb
                      and o.payload_json#>>'{delivery_outcome,claim_id}'=o.payload_json#>>'{delivery_claim,claim_id}'
                      and o.payload_json#>'{delivery_outcome,attempt}'=to_jsonb(o.attempt_count),false))
                    or (o.payload_json#>>'{email_items,0,source_sha256}'=s.source_sha256
                      and o.payload_json#>>'{email_notification,work_epoch}'=extract(epoch from w.updated_at)::text)))
            order by w.due_at nulls last,w.updated_at,w.work_item_id limit 5""",(binding_id,MAILBOX))
        ids=[r[0] for r in cursor.fetchall()]
        queued=sum(bool(_queue_email_item(cursor,binding_id,work)) for work in ids)
    return {"queued":queued,"status":"canonical_new_email_material_observed"}


def queue_reconnect_notice(binding_id, link, **db):
    """One honest generic/reconnect notice in the existing rail per success epoch."""
    with transaction(**db) as cursor:
        state=_email_connection_state(cursor,binding_id,lock=True)
        if not state or not state['incident']:
            return
        key=stable_id('EMAILHEALTH',binding_id,state['success_epoch'])
        last=state['last_completed_at']
        text=('CHARLIE Gmail refresh is not current. Last successful refresh: '+
              (last.isoformat() if last is not None else 'unknown')+'. '
              'Retained email work may be stale; no current action list is being sent. '
              'Mailbox changes remain disabled.')
        if state['error']:
            text+=' Connector issue: '+_email_one_line(state['error'],80)+'.'
        if state['status']=='reconnect_required':
            text+=' Renew Google consent using this owner-authenticated link:\n'+str(link)
        _queue(cursor,binding_id,key,text,'private_email_admin',notification={
            'version':'email_notification_v1','kind':'health','key':key,'success_epoch':state['success_epoch']})


def owner_binding_active(binding_id, chat_id, **db):
    with transaction(read_only=True, **db) as cursor:
        cursor.execute("""select exists(select 1 from public.charlie_owner_bindings
            where binding_id=%s and telegram_chat_id=%s and status='active')""", (binding_id, str(chat_id)))
        return cursor.fetchone()[0] is True


EMAIL_FRESH_SQL = """(c.status='connected' and c.last_completed_at is not null
    and c.last_started_at is not null and c.last_completed_at>=c.last_started_at
    and c.last_error_code='' and c.lease_id is null and c.lease_until is null
    and c.next_cycle_at>clock_timestamp())"""
EMAIL_INCIDENT_EPOCH_SQL = "coalesce(extract(epoch from c.last_completed_at)::text,'never:'||extract(epoch from c.created_at)::text)"
EMAIL_HEALTH_SQL = "(c.status='reconnect_required' or c.last_error_code<>'' or (c.lease_id is null and not " + EMAIL_FRESH_SQL + "))"
EMAIL_IRRELEVANT_SQL = """exists(select 1 from public.charlie_owner_intents f
    join public.charlie_conversation_messages om on om.message_id=f.owner_message_id and om.thread_id=f.thread_id and om.role='owner'
    join public.charlie_conversation_threads ft on ft.thread_id=f.thread_id and ft.binding_id=s.binding_id and ft.status='active'
    where f.intent_type='email_owner_feedback_v1' and f.status='executed' and f.confidence=1
      and f.risk_flags_json='[]'::jsonb and f.args_json->>'work_item_id'=w.work_item_id
      and f.args_json->>'kind'='irrelevant' and (f.args_json->>'source_sha256'=s.source_sha256
        or exists(select 1 from public.charlie_tool_executions fe
          join public.charlie_owner_intents fi on fi.intent_id=fe.intent_id and fi.thread_id=f.thread_id
          where fi.intent_type='email_admin_reconcile' and fi.status='executed'
            and fi.args_json->>'source_sha256'=f.args_json->>'source_sha256'
            and fi.args_json->>'source_message_id'=w.source_message_id
            and fe.tool_name='agent.charlie-admin.email_admin_readonly' and fe.status='succeeded'
            and fe.args_json#>>'{email_material,key}'=s.assessment#>>'{email_material,key}')
        or s.assessment#>'{email_material,new_inbound_ids}'='[]'::jsonb))"""
EMAIL_OUTBOX_READY_SQL = """exists(select 1 from app_private.charlie_gmail_connections c
    join public.charlie_owner_bindings b on b.binding_id=c.binding_id and b.status='active'
    where c.binding_id=o.payload_json->>'binding_id' and b.telegram_chat_id=o.payload_json->>'chat_id'
      and c.mailbox='charlnieuwendyk@gmail.com' and c.scope='https://www.googleapis.com/auth/gmail.readonly'
      and o.payload_json#>>'{email_notification,version}'='email_notification_v1'
      and o.payload_json#>>'{email_notification,key}'=o.idempotency_key
      and ((o.payload_json#>>'{email_notification,kind}'='health' and """ + EMAIL_HEALTH_SQL + """
            and o.payload_json#>>'{email_notification,success_epoch}'=""" + EMAIL_INCIDENT_EPOCH_SQL + """)
        or (o.payload_json#>>'{email_notification,kind}'='action' and """ + EMAIL_FRESH_SQL + """
            and exists(select 1 from public.charlie_email_sources s
              join public.charlie_admin_work_items w on w.work_item_id=s.work_item_id and w.binding_id=s.binding_id
              join public.charlie_conversation_messages sm on sm.message_id=w.source_message_id and sm.role='tool'
                and sm.metadata_json->>'source'='gmail' and sm.metadata_json->>'mailbox'=s.mailbox
                and sm.metadata_json->>'thread_id'=s.thread_id
              join public.charlie_conversation_threads st on st.thread_id=sm.thread_id
                and st.binding_id=s.binding_id and st.status='active'
              where s.binding_id=c.binding_id and s.mailbox=c.mailbox and s.status='assessed'
                and w.assigned_agent='charlie-admin' and w.status in ('open','waiting_owner','waiting_external','in_progress')
                and s.source_sha256=o.payload_json#>>'{email_items,0,source_sha256}'
                and w.work_item_id=o.payload_json#>>'{email_items,0,work_item_id}'
                and case when jsonb_typeof(o.payload_json->'email_items')='array'
                    then jsonb_array_length(o.payload_json->'email_items') else 0 end=1
                and s.assessment#>>'{email_material,version}'='email_material_v1'
                and s.assessment#>'{email_material,eligible}'='true'::jsonb
                and s.assessment#>>'{email_material,key}'=o.idempotency_key
                and s.assessment->>'disposition' in ('action_needed','waiting_external')
                and extract(epoch from w.updated_at)::text=o.payload_json#>>'{email_notification,work_epoch}'
                and w.status=o.payload_json#>>'{email_notification,work_status}'
                and coalesce(w.worker_run_id,'')=o.payload_json#>>'{email_notification,worker_run_id}'
                and not (""" + EMAIL_IRRELEVANT_SQL + ")))))"


def _email_connection_state(cursor, binding_id, *, lock=False):
    cursor.execute("""select c.status,c.last_started_at,c.last_completed_at,c.next_cycle_at,c.last_error_code,
        c.lease_id,c.lease_until,c.created_at,clock_timestamp(),"""+EMAIL_INCIDENT_EPOCH_SQL+"""
        from app_private.charlie_gmail_connections c
        join public.charlie_owner_bindings b on b.binding_id=c.binding_id and b.status='active'
        where c.binding_id=%s and c.mailbox=%s and c.scope=%s"""+
        (" for update of c for share of b" if lock else ""), (binding_id,MAILBOX,SCOPE))
    row=cursor.fetchone()
    if not row:
        return None
    status,started,completed,due,error,lease,until,created,now,epoch=row
    current=bool(status=='connected' and started is not None and completed is not None
        and completed>=started and not error and lease is None and until is None and due>now)
    incident=bool(status=='reconnect_required' or error or (lease is None and not current))
    return {"current":current,"incident":incident,"status":status,"last_completed_at":completed,
            "error":str(error or ''),"success_epoch":epoch}


def _email_material(binding_id, work_id, snapshot, assessment, baseline, *, new_source=False):
    """Trusted snapshot membership, not labels, wording, age, SHA or owner notes."""
    from modules.charlie.admin_work import _email_ids
    ids=_email_ids([m['message_id'] for m in snapshot['messages']])
    inbound=sorted(m['message_id'] for m in snapshot['messages'] if m.get('outbound') is False)
    previous=set(baseline['message_ids']) if baseline else set()
    evidence=set(assessment['evidence_message_ids'])
    added=sorted(mid for mid in inbound if mid not in previous and mid in evidence)
    prior=baseline.get('material') if baseline else None
    if isinstance(prior,dict) and prior.get('version')=='email_material_v1' and not added:
        key=prior.get('key')
    else:
        key=stable_id('EMAILMATERIAL',binding_id,MAILBOX,snapshot['thread_id'],work_id,
                      json.dumps(inbound,separators=(',',':'),ensure_ascii=True))
    if not isinstance(key,str) or not re.fullmatch(r'EMAILMATERIAL-[0-9A-F]{20}',key):
        raise ValueError('email_material_key_invalid')
    eligible=bool(assessment['disposition'] in {'action_needed','waiting_external'} and inbound
        and ((baseline is not None and (added or (isinstance(prior,dict) and prior.get('eligible') is True)))
             or (new_source and added)))
    return {'version':'email_material_v1','key':key,'message_ids':ids,'inbound_ids':inbound,
            'new_inbound_ids':added,'eligible':eligible}


def _queue_email_item(cursor, binding_id, work_id):
    cursor.execute("""select s.thread_id,s.source_sha256,s.assessment,w.status,w.updated_at,w.worker_run_id,
        w.title,w.next_action,w.due_at,extract(epoch from w.updated_at)::text
        from public.charlie_email_sources s join public.charlie_admin_work_items w
          on w.work_item_id=s.work_item_id and w.binding_id=s.binding_id
        join public.charlie_conversation_messages sm on sm.message_id=w.source_message_id and sm.role='tool'
          and sm.metadata_json->>'source'='gmail' and sm.metadata_json->>'mailbox'=s.mailbox
          and sm.metadata_json->>'thread_id'=s.thread_id
        join public.charlie_conversation_threads st on st.thread_id=sm.thread_id
          and st.binding_id=s.binding_id and st.status='active'
        where s.binding_id=%s and w.work_item_id=%s and s.mailbox=%s and s.status='assessed'
          and w.assigned_agent='charlie-admin' and w.status in ('open','waiting_owner','waiting_external','in_progress')
          and not ("""+EMAIL_IRRELEVANT_SQL+")",(binding_id,work_id,MAILBOX))
    row=cursor.fetchone()
    if not row:
        return False
    thread,source,assessment,status,updated,run,title,next_action,due,epoch=row
    material=(assessment or {}).get('email_material') or {}
    if (material.get('version')!='email_material_v1' or material.get('eligible') is not True
            or not re.fullmatch(r'EMAILMATERIAL-[0-9A-F]{20}',str(material.get('key') or ''))
            or assessment.get('disposition') not in {'action_needed','waiting_external'}):
        return False
    descriptor={'work_item_id':work_id,'source_sha256':source,
        'version':email_feedback_version(binding_id,work_id,source,status,updated,run)}
    presentation=assessment.get('presentation') or {}
    card={'sender':presentation.get('sender'),'subject':presentation.get('subject'),
          'summary':assessment.get('summary'),'next_action':next_action,'due_at':str(due) if due else None}
    from modules.charlie.admin_work import project_email_owner_feedback
    feedback=project_email_owner_feedback(cursor,binding_id,[work_id])
    if work_id in feedback and feedback[work_id]['source_sha256']==source:
        card['owner_feedback']=feedback[work_id]
    _queue(cursor,binding_id,material['key'],render_email_card(card,compact=True),'private_email_brief',email_items=[descriptor],
        notification={'version':'email_notification_v1','kind':'action','key':material['key'],
                      'work_epoch':epoch,'work_status':status,'worker_run_id':run or ''})
    return True


def email_notification_ready(item, binding_id, **db):
    """Current exact claim + source/work state before the external send; no lock spans HTTP."""
    if (not isinstance(item,dict) or type(item.get('expected_attempt')) is not int
            or not isinstance(item.get('claim_id'),str) or not isinstance(item.get('payload'),dict)
            or item['payload'].get('binding_id')!=binding_id):
        return False
    with transaction(read_only=True,**db) as cursor:
        cursor.execute("""select exists(select 1 from public.charlie_notification_outbox o
            where o.outbox_id=%s and o.status='sending' and o.attempt_count=%s
              and o.payload_json#>>'{delivery_claim,claim_id}'=%s and o.payload_json=%s::jsonb
              and """+EMAIL_OUTBOX_READY_SQL+")",(item['outbox_id'],item['expected_attempt'],item['claim_id'],_json(item['payload'])))
        return cursor.fetchone()[0] is True
