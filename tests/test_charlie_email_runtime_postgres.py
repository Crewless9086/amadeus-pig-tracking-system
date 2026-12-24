"""Production-shaped connector -> registered agent -> existing durable ledger, owned PG."""

import json

import pytest

from modules.charlie import email_runtime
from modules.charlie.email_sync import extract_thread
from modules.charlie.gmail_client import MAILBOX, SCOPE, seal_secret
from tests.test_charlie_email_postgres import URL, page, schema, setup
from tests.test_charlie_email_sync import message
from tests.test_charlie_gmail_client import Response

pytestmark = pytest.mark.skipif(not URL, reason="explicit disposable CHARLIE_EMAIL_TEST_DATABASE_URL required")


def test_actual_cycle_delegates_retains_same_item_on_later_reply_and_reports_coverage(setup, monkeypatch):
    import psycopg
    from modules.agents import charlie_admin
    from modules.charlie import email_store
    env = {"CHARLIE_EMAIL_ENABLED": "1", "CHARLIE_EXECUTIVE_ENABLED": "1",
        "CHARLIE_TELEGRAM_BOT_TOKEN": "synthetic-bot", "CHARLIE_TELEGRAM_WEBHOOK_SECRET": "s" * 40,
        "CHARLIE_TELEGRAM_OWNER_USER_ID": "1", "CHARLIE_TELEGRAM_OWNER_CHAT_ID": "1",
        "CHARLIE_GMAIL_CLIENT_ID": setup.client_id, "CHARLIE_GMAIL_CLIENT_SECRET": setup.client_secret,
        "CHARLIE_GMAIL_REDIRECT_URI": setup.redirect_uri, "CHARLIE_GMAIL_ENCRYPTION_KEY": setup.encryption_key,
        "CHARLIE_LLM_ENABLED": "1", "CHARLIE_LLM_MODEL": "gpt-4.1-mini-2025-04-14", "OPENAI_API_KEY": "synthetic",
        "RENDER_GIT_COMMIT": "a" * 40, "RENDER_INSTANCE_ID": "synthetic-owned-test"}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(email_runtime, "configured_binding", lambda *_: "OWNER")
    with psycopg.connect(URL) as db:
        db.execute("update app_private.charlie_gmail_connections set refresh_ciphertext=%s",
                   (seal_secret(setup, "synthetic-refresh"),))
    model_requests, api_requests = [], []
    messages = [message()]

    def google(request, **_):
        api_requests.append(request)
        if request.method == "POST":
            assert request.full_url == "https://oauth2.googleapis.com/token"
            return Response({"access_token": "synthetic-access", "token_type": "Bearer", "scope": SCOPE})
        if request.full_url.endswith("/profile"):
            return Response({"emailAddress": MAILBOX, "historyId": "100"})
        if "/threads/" in request.full_url:
            return Response({"id": "t1", "messages": messages})
        if "/messages?" in request.full_url:
            return Response({"messages": [{"id": messages[-1]["id"], "threadId": "t1"}]})
        if "/history?" in request.full_url:
            return Response({"historyId": "200", "history": [{"messagesAdded": [
                {"message": {"id": messages[-1]["id"], "threadId": "t1"}}]}]})
        raise AssertionError("unreviewed Gmail transport path")

    def model(request, **kwargs):
        assert kwargs["purpose"] == "charlie_email_admin"
        model_requests.append(json.loads(request.data))
        latest = messages[-1]["id"]
        return Response({"choices": [{"message": {"content": json.dumps({
            "disposition": "action_needed", "title": "Review quote", "summary": "The supplier requests a quote review.",
            "next_action": "Review the supplied quote.", "urgent": False, "due_at": "2026-12-07T10:00:00+02:00",
            "evidence_message_ids": [latest], "confidence": .99})}}]})

    monkeypatch.setattr(charlie_admin, "budgeted_urlopen", model)
    first = email_runtime.reconcile_email(environ=env, http_open=google, db={"database_url": URL})
    assert first["status"] == "email_cycle_retained" and len(first["assessed"]) == 1
    assert first["mailbox_write_count"] == 0 and first["coverage"]["scope_complete"] is False
    first_item = first["assessed"][0]["work_item_id"]
    assert email_runtime.reconcile_email(environ=env, http_open=google, db={"database_url": URL})["status"] == "email_cycle_not_due_or_claimed"
    with psycopg.connect(URL) as db:
        db.execute("update app_private.charlie_gmail_connections set next_cycle_at=now()-interval '1 second'")
    messages.append(message("m2", date=2))
    later = email_runtime.reconcile_email(environ=env, http_open=google, db={"database_url": URL})
    assert later["assessed"][0]["work_item_id"] == first_item
    brief = email_store.email_brief("OWNER", database_url=URL)
    assert brief["open_total"] == 1 and brief["source_counts"] == {"assessed": 1}
    assert brief["items"][0]["work_item_id"] == first_item
    assert all(label in brief["summary"] for label in (
        "EMAIL DIGEST", "From:", "Subject:", "Summary:", "Suggested next step:"))
    assert first_item not in brief["summary"]
    assert "https://mail.google.com/" not in brief["summary"]
    assert len(model_requests) == 2
    assert all(r.method == "GET" or r.full_url == "https://oauth2.googleapis.com/token" for r in api_requests)
    with psycopg.connect(URL) as db:
        assert db.execute("select count(*) from public.charlie_admin_work_items").fetchone()[0] == 1
        assert db.execute("select count(*) from public.charlie_tool_executions").fetchone()[0] == 2
        assert db.execute("select last_worker_instance,last_source_commit from app_private.charlie_gmail_connections").fetchone() == ("synthetic-owned-test", "a" * 40)


def test_outbox_consumer_partition_and_unknown_delivery_never_requeues(setup):
    from modules.charlie.executive_store import claim_pending_outbox, complete_outbox
    from modules.charlie.email_store import queue_morning_brief
    import psycopg
    _retain_scheduled_material(setup)
    queue_morning_brief("OWNER", "2026-12-06", "Caller text is not authority", database_url=URL)
    queue_morning_brief("OWNER", "2026-12-06", "Synthetic private brief", database_url=URL)
    assert claim_pending_outbox(database_url=URL)[0]["items"] == []
    result, code = claim_pending_outbox(event_types=("private_email_brief",), database_url=URL)
    assert code == 200 and len(result["items"]) == 1
    item = result["items"][0]
    assert item["payload"]["binding_id"] == "OWNER" and item["payload"]["chat_id"] == "1"
    assert complete_outbox(item["outbox_id"], sent=False, uncertain=True,
        error="synthetic delivery unknown", expected_attempt=item["expected_attempt"],
        expected_claim_id=item["claim_id"], database_url=URL)[0]["status"] == "dead_letter"
    assert claim_pending_outbox(event_types=("private_email_brief",), database_url=URL)[0]["items"] == []
    with psycopg.connect(URL) as db:
        assert db.execute("select count(*) from public.charlie_notification_outbox").fetchone()[0] == 1



def test_actual_delivery_rechecks_owner_and_retains_provider_receipt(setup, monkeypatch):
    from functools import partial
    from modules.charlie import executive_store, email_store, private_runtime
    import psycopg
    env = {"CHARLIE_PRIVATE_EXECUTIVE_ENABLED":"1", "CHARLIE_PRIVATE_TELEGRAM_BOT_TOKEN":"synthetic",
        "CHARLIE_PRIVATE_TELEGRAM_WEBHOOK_SECRET":"s"*32, "CHARLIE_PRIVATE_TELEGRAM_OWNER_USER_ID":"1",
        "CHARLIE_PRIVATE_TELEGRAM_OWNER_CHAT_ID":"1"}
    monkeypatch.setattr(email_runtime, "configured_binding", lambda *_: "OWNER")
    monkeypatch.setattr(executive_store, "claim_pending_outbox", partial(executive_store.claim_pending_outbox, database_url=URL))
    monkeypatch.setattr(executive_store, "complete_outbox", partial(executive_store.complete_outbox, database_url=URL))
    monkeypatch.setattr(email_store, "owner_binding_active", partial(email_store.owner_binding_active, database_url=URL))
    sent = []
    def send(chat, text, **_):
        sent.append((chat,text))
        return {"success":True,"telegram_message_id":42,"telegram_chat_id":"1","telegram_date":123},200
    monkeypatch.setattr(private_runtime,"send_private_telegram_message",send)
    monkeypatch.setattr(email_store,"email_notification_ready",partial(email_store.email_notification_ready,database_url=URL))
    _retain_scheduled_material(setup)
    email_store.queue_morning_brief("OWNER","2026-12-06","Synthetic verified finding",database_url=URL)
    result = email_runtime.deliver_email_notifications(environ=env)
    assert result["items"][0]["provider_accepted"] is True and len(sent)==1
    assert email_runtime.deliver_email_notifications(environ=env)["items"] == []
    with psycopg.connect(URL) as db:
        row=db.execute("select status,payload_json from public.charlie_notification_outbox").fetchone()
        assert row[0]=='sent' and row[1]["delivery_receipt"]["telegram_message_id"]==42
    _retain_scheduled_material(setup,later_id="synthetic-new-material")
    email_store.queue_morning_brief("OWNER","2026-12-07","Must not reach revoked owner",database_url=URL)
    with psycopg.connect(URL) as db: db.execute("update public.charlie_owner_bindings set status='revoked'")
    result=email_runtime.deliver_email_notifications(environ=env)
    assert result["items"]==[] and len(sent)==1
    assert email_store.email_brief("OWNER",database_url=URL)["status"]=='gmail_not_connected'



def _retain_scheduled_material(config, *, later_id=None, urgent=False):
    """Normal source+assessment producer, only in the guarded disposable database."""
    import copy
    import psycopg
    from modules.charlie import email_store
    from modules.charlie.email_sync import message_fingerprint
    from tests.test_charlie_email_admin import snapshot,result
    source=copy.deepcopy(snapshot())
    if later_id:
        source['messages'].append({**source['messages'][0],'message_id':later_id,'outbound':False})
        source['latest_message_id']=later_id
    source['source_sha256']=message_fingerprint(source['messages'])
    assessment={**result(),'urgent':urgent,'evidence_message_ids':[source['latest_message_id']]}
    packet={'success':True,'assessment':assessment,
        'sources':[{'mailbox':MAILBOX,'thread_id':source['thread_id'],'sha256':source['source_sha256']}],
        'agent':{'agent_id':'charlie-admin','run_id':'ARUN-SYNTHETIC','evidence_sufficient':True}}
    with psycopg.connect(URL) as db:
        db.execute("update app_private.charlie_gmail_connections set next_cycle_at=now()-interval '1 second'")
    claim=email_store.claim_cycle('OWNER',config,database_url=URL)
    email_store.finish_page('OWNER',claim['lease_id'],page(source),database_url=URL)
    saved=email_store.save_assessment('OWNER',claim['lease_id'],source,packet,database_url=URL)
    email_store.finish_cycle('OWNER',claim['lease_id'],database_url=URL)
    return saved,source



def test_stale_cards_stay_unclaimed_and_one_health_incident_survives_restart(setup):
    import psycopg
    from modules.charlie import email_store as es
    from modules.charlie.executive_store import claim_pending_outbox,complete_outbox
    _retain_scheduled_material(setup,urgent=True)
    es.queue_morning_brief('OWNER','day-one','untrusted',database_url=URL)
    with psycopg.connect(URL) as db:
        db.execute("update app_private.charlie_gmail_connections set last_started_at=clock_timestamp(),last_error_code='google_http_error'")
    assert claim_pending_outbox(event_types=('private_email_brief',),owner_chat_id='1',database_url=URL)[0]['items']==[]
    for _ in range(2):
        es.queue_reconnect_notice('OWNER','https://example.invalid/owner-auth',database_url=URL)
        es.queue_morning_brief('OWNER','another-day','old retained work',database_url=URL)
    with psycopg.connect(URL) as db:
        assert db.execute("select count(*),max(attempt_count) from public.charlie_notification_outbox where event_type='private_email_brief'").fetchone()==(1,0)
        health=db.execute("select payload_json from public.charlie_notification_outbox where payload_json#>>'{email_notification,kind}'='health'").fetchall()
        assert len(health)==1 and 'Last successful refresh:' in health[0][0]['private_text']
        assert 'Renew Google consent' not in health[0][0]['private_text']
    _retain_scheduled_material(setup)
    item=claim_pending_outbox(event_types=('private_email_brief',),owner_chat_id='1',database_url=URL)[0]['items'][0]
    assert es.email_notification_ready(item,'OWNER',database_url=URL)
    complete_outbox(item['outbox_id'],sent=False,uncertain=True,error='synthetic unknown',
                   expected_attempt=item['expected_attempt'],expected_claim_id=item['claim_id'],database_url=URL)
    es.queue_morning_brief('OWNER','later-day','no resend',database_url=URL)
    assert claim_pending_outbox(event_types=('private_email_brief',),owner_chat_id='1',database_url=URL)[0]['items']==[]


def test_real_scheduled_entry_reconstructs_process_state_but_keeps_durable_item_key(setup,monkeypatch):
    from functools import partial
    from datetime import datetime
    from modules.charlie import email_store as es
    import psycopg
    _retain_scheduled_material(setup)
    for name,value in {'CHARLIE_EMAIL_ENABLED':'1','RENDER':'true','RENDER_SERVICE_ID':'synthetic','RENDER_INSTANCE_ID':'synthetic'}.items():
        monkeypatch.setenv(name,value)
    monkeypatch.setattr(email_runtime,'oauth_config',lambda *_:setup)
    monkeypatch.setattr(email_runtime,'configured_binding',lambda *_:'OWNER')
    monkeypatch.setattr(email_runtime,'reconcile_email',lambda:{'success':True,'status':'email_cycle_retained'})
    monkeypatch.setattr(email_runtime,'deliver_email_notifications',lambda:None)
    for name in ('email_brief','queue_morning_brief','queue_reconnect_notice'):
        monkeypatch.setattr(es,name,partial(getattr(es,name),database_url=URL))
    class Clock:
        @classmethod
        def now(cls,tz):return datetime(2026,12,4,9,tzinfo=tz)
    class EndTick(BaseException):pass
    class Event:
        def wait(self,*args):raise EndTick()
    class Thread:
        def __init__(self,*,target,**kwargs):self.target=target
        def start(self):
            try:self.target()
            except EndTick:pass
    monkeypatch.setattr(email_runtime,'datetime',Clock);monkeypatch.setattr(email_runtime,'Event',Event);monkeypatch.setattr(email_runtime,'Thread',Thread)
    for _ in range(2):
        monkeypatch.setattr(email_runtime,'_started',False)
        assert email_runtime.start_email_runtime() is True
    with psycopg.connect(URL) as db:
        assert db.execute("select count(*) from public.charlie_notification_outbox where payload_json#>>'{email_notification,kind}'='action'").fetchone()[0]==1


def test_scheduled_queue_concurrency_keeps_one_material_reservation(setup):
    from concurrent.futures import ThreadPoolExecutor
    from modules.charlie.email_store import queue_morning_brief
    import psycopg
    _retain_scheduled_material(setup)
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(lambda day:queue_morning_brief('OWNER',day,'not authoritative',database_url=URL),('day-a','day-b')))
    with psycopg.connect(URL) as db:
        assert db.execute("select count(*) from public.charlie_notification_outbox where payload_json#>>'{email_notification,kind}'='action'").fetchone()[0]==1
