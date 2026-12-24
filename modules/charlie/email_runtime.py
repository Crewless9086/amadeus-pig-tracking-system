"""One native Admin reconciliation loop in the existing hosted CHARLIE process."""

from __future__ import annotations

import os
import logging
from urllib.parse import urlsplit
from datetime import datetime
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo

from modules.charlie import email_store as store
from modules.charlie.agent_runtime import delegate_to_agent
from modules.charlie.email_sync import extract_thread, live_history_during_backfill, new_checkpoint, read_page
from modules.charlie.gmail_client import GmailClient, GmailError, OAuthConfig, refresh_access
from modules.charlie.private_policy import private_policy
from modules.charlie.private_store import stable_id

_start_lock = Lock()
_started = False


def oauth_config(environ=None):
    source = os.environ if environ is None else environ
    return OAuthConfig(str(source.get("CHARLIE_GMAIL_CLIENT_ID") or ""),
        str(source.get("CHARLIE_GMAIL_CLIENT_SECRET") or ""),
        str(source.get("CHARLIE_GMAIL_REDIRECT_URI") or ""),
        str(source.get("CHARLIE_GMAIL_ENCRYPTION_KEY") or ""))


def configured_binding(environ=None):
    policy = private_policy(environ)
    if not policy["enabled"]:
        raise GmailError("gmail_private_owner_unavailable")
    return stable_id("OWNER", policy["owner_user_id"], policy["owner_chat_id"])


def reconcile_email(*, environ=None, http_open=None, db=None):
    """A checkpoint page + at most three delegated assessments, never a mailbox write."""
    source = os.environ if environ is None else environ
    if str(source.get("CHARLIE_EMAIL_ENABLED") or "").strip() != "1":
        return {"success": True, "status": "email_loop_disabled"}
    db = db or {}
    config, binding = oauth_config(source), configured_binding(source)
    claimed = store.claim_cycle(binding, config,
        worker_instance=str(source.get("RENDER_INSTANCE_ID") or ""),
        source_commit=str(source.get("RENDER_GIT_COMMIT") or ""), **db)
    if not claimed:
        return {"success": True, "status": "email_cycle_not_due_or_claimed"}
    lease = claimed["lease_id"]
    try:
        access, rotated = refresh_access(config, claimed["refresh_ciphertext"], http_open=http_open)
        if rotated:
            # Persist immediately; a later source failure must not lose token rotation.
            store.save_rotated_refresh(binding, lease, rotated, **db)
        client = GmailClient(access, http_open=http_open)
        profile = client.profile()  # actual account checked on every fresh cycle
        checkpoint = claimed["checkpoint"] or new_checkpoint(profile)
        unavailable = set()
        try:
            if claimed["checkpoint"] and checkpoint["phase"] == "initial":
                live = live_history_during_backfill(client, checkpoint)
                checkpoint = live["checkpoint"]
                if checkpoint.get("live_page_token"):
                    page = live
                else:
                    store.finish_page(binding, lease, live, **db)
                    unavailable.update(row["thread_id"] for row in live["held"]
                                       if row["reason"] == "gmail_thread_unavailable")
                    if unavailable:
                        page = read_page(client, checkpoint, already_unavailable=frozenset(unavailable))
                    else:
                        page = read_page(client, checkpoint)
            else:
                page = read_page(client, checkpoint)
        except GmailError as exc:
            if exc.code != "gmail_history_resync_required":
                raise
            # Expired provider history is a new bounded initial scan, not completion.
            page = read_page(client, new_checkpoint(profile))
            page["coverage"]["resync_reason"] = "provider_history_expired"
        store.finish_page(binding, lease, page, **db)
        unavailable.update(row["thread_id"] for row in page["held"]
                           if row["reason"] == "gmail_thread_unavailable")
        assessed, held = [], []
        for thread_id in store.pending_threads(binding, lease, **db):
            if thread_id in unavailable:
                continue  # Leave this committed hold eligible for a later cycle.
            try:
                snapshot = extract_thread(client.thread(thread_id))
                packet, code = delegate_to_agent("charlie-admin", {
                    "goal": "Assess this source-linked email thread under the standing read-only Admin scope.",
                    "capability": "email_admin_readonly", "known_context": {"gmail_thread": snapshot}})
                if code >= 400 or packet.get("success") is not True:
                    reason = "admin_model_budget_held" if packet.get("status") == "admin_model_budget_held" else "admin_model_or_evidence_held"
                    store.hold_thread(binding, lease, thread_id, reason, **db)
                    held.append({"thread_id": thread_id, "reason": reason})
                    continue
                saved = store.save_assessment(binding, lease, snapshot, packet, **db)
                assessed.append({"thread_id": thread_id, **saved})
            except GmailError as exc:
                store.hold_thread(binding, lease, thread_id, exc.code, **db)
                held.append({"thread_id": thread_id, "reason": exc.code})
        final_coverage = store.finish_cycle(binding, lease, **db)
        # The cycle and its source/coverage changes have committed. A wake is
        # coordination only; failure never replays mail or changes its result.
        if source.get("CHARLIE_CEO_WORKER_ENABLED") == "1":
            wake_unconfirmed = False
            try:
                from modules.charlie.executive_store import request_ceo_wake
                wake, wake_status = request_ceo_wake(binding, reason="source_changed", **db)
                wake_unconfirmed = wake_status >= 400 or wake.get("success") is not True
            except Exception:
                wake_unconfirmed = True
            if wake_unconfirmed:
                try:
                    logging.getLogger(__name__).warning("charlie_ceo_email_wake_unconfirmed")
                except Exception:
                    # Even a failed optional log handler cannot undo known mail custody.
                    pass
        return {"success": True, "status": "email_cycle_retained", "assessed": assessed,
            "held": held, "coverage": final_coverage, "mailbox_write_count": 0}
    except Exception as exc:
        code = exc.code if isinstance(exc, GmailError) else "email_cycle_internal_failure"
        try:
            store.finish_cycle(binding, lease, error_code=code,
                reconnect=code == "google_reconnect_required", **db)
        except Exception:
            # Lost/uncertain commit or lease never causes an operation replay here.
            return {"success": False, "status": "email_cycle_custody_uncertain", "error_code": code}
        return {"success": False, "status": "email_cycle_held", "error_code": code}


def deliver_email_notifications(*, environ=None):
    """Canonical email-only claims; current source checked before each external send."""
    from modules.charlie.executive_store import claim_pending_outbox, complete_outbox
    from modules.charlie.private_runtime import send_private_telegram_message
    policy = private_policy(environ)
    if not policy["enabled"]:
        return {"success":False,"status":"private_owner_unavailable"}
    claimed,status=claim_pending_outbox(limit=3,event_types=("private_email_admin","private_email_brief"),
                                      owner_chat_id=policy["owner_chat_id"])
    if status>=400:
        return claimed
    results=[]
    for item in claimed["items"]:
        payload=item["payload"]
        if (type(item.get("expected_attempt")) is not int or not isinstance(item.get("claim_id"),str)
                or item.get("expected_claim_id",item["claim_id"])!=item["claim_id"]):
            results.append({"outbox_id":item["outbox_id"],"status":"email_claim_unbound_held"})
            continue
        fence={"expected_attempt":item["expected_attempt"],"expected_claim_id":item["claim_id"]}
        if (str(payload.get("chat_id"))!=policy["owner_chat_id"]
                or payload.get("binding_id")!=configured_binding(environ)
                or not store.owner_binding_active(payload.get("binding_id"),policy["owner_chat_id"])):
            complete_outbox(item["outbox_id"],sent=False,uncertain=False,error="email_owner_binding_changed",**fence)
            results.append({"outbox_id":item["outbox_id"],"status":"owner_binding_denied"})
            continue
        try:
            descriptors=store.email_feedback_items(payload.get("email_items"))
            markup=store.email_feedback_keyboard(descriptors)
            ready=store.email_notification_ready(item,payload["binding_id"])
        except Exception:
            ready=False
        if not ready:
            complete_outbox(item["outbox_id"],sent=False,uncertain=False,
                           error="email_current_source_or_claim_not_proven_no_send",**fence)
            results.append({"outbox_id":item["outbox_id"],"status":"email_source_not_current_held"})
            continue
        if markup:
            response,code=send_private_telegram_message(policy["owner_chat_id"],payload.get("private_text"),
                                                       reply_markup=markup,environ=environ)
        else:
            response,code=send_private_telegram_message(policy["owner_chat_id"],payload.get("private_text"),environ=environ)
        sent=(code<400 and response.get("success") is True and type(response.get("telegram_message_id")) is int
              and str(response.get("telegram_chat_id"))==policy["owner_chat_id"])
        completed,completion_status=complete_outbox(item["outbox_id"],sent=sent,uncertain=not sent,
            error="" if sent else "email_telegram_delivery_unknown_no_automatic_retry",
            delivery_receipt={key:response.get(key) for key in
                ("telegram_message_id","telegram_chat_id","telegram_date")} if sent else None,**fence)
        results.append({"outbox_id":item["outbox_id"],"provider_accepted":sent,
                        "completion_confirmed":completion_status<400 and completed.get("success") is True})
    return {"success":True,"status":"email_notifications_observed","items":results}


def start_email_runtime():
    """Opt-in only. Multiple gunicorn processes share the canonical due/lease row."""
    global _started
    if (os.environ.get("CHARLIE_EMAIL_ENABLED") != "1" or os.environ.get("RENDER") != "true"
            or not os.environ.get("RENDER_SERVICE_ID") or not os.environ.get("RENDER_INSTANCE_ID")):
        return False
    try:
        oauth_config()
        configured_binding()
    except GmailError:
        logging.getLogger(__name__).error("charlie_email_runtime_not_started: configuration_unavailable")
        return False
    with _start_lock:
        if _started:
            return False
        _started = True
        def loop():
            wait = Event()
            while True:
                try:
                    cycle = reconcile_email()
                    parsed = urlsplit(oauth_config().redirect_uri)
                    store.queue_reconnect_notice(configured_binding(),
                        f"{parsed.scheme}://{parsed.netloc}/api/charlie/private/gmail/connect")
                    now = datetime.now(ZoneInfo("Africa/Johannesburg"))
                    if (now.hour >= 8 and cycle.get("success") is True
                            and cycle.get("status") == "email_cycle_retained"):
                        binding = configured_binding()
                        brief = store.email_brief(binding)
                        if brief.get("success"):
                            store.queue_morning_brief(binding, now.date(), brief["summary"], email_items=brief.get("email_items"))
                    deliver_email_notifications()
                except Exception:
                    # No raw exception/connection/mail/token output. Canonical state
                    # retains last completed/start/error and next due observation.
                    pass
                wait.wait(60)
        Thread(target=loop, name="charlie-email-admin", daemon=True).start()
    return True
