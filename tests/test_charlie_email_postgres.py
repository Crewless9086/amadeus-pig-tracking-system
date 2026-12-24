"""Real transactions in one explicitly named, loopback-only disposable database."""

import copy
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from cryptography.fernet import Fernet

from modules.charlie import email_store as store
from modules.charlie.email_sync import message_fingerprint, new_checkpoint
from modules.charlie.gmail_client import CALLBACK_PATH, MAILBOX, SCOPE, GmailError, OAuthConfig, begin_authorization
from tests.test_charlie_email_admin import result, snapshot

URL = os.environ.get("CHARLIE_EMAIL_TEST_DATABASE_URL", "")
ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not URL, reason="explicit disposable CHARLIE_EMAIL_TEST_DATABASE_URL required")


@pytest.fixture(scope="module", autouse=True)
def schema():
    import psycopg
    parsed = urlsplit(URL)
    assert parsed.hostname in {"127.0.0.1", "localhost"} and parsed.path == "/charlie_phase_two_test"
    assert not parsed.query and parsed.port not in (None, 5432)
    with psycopg.connect(URL) as db:
        assert db.info.dbname == "charlie_phase_two_test" and int(db.info.server_version) >= 170000
        for role in ("anon", "authenticated", "service_role"):
            if not db.execute("select 1 from pg_roles where rolname=%s", (role,)).fetchone():
                db.execute(psycopg.sql.SQL("create role {} nologin").format(psycopg.sql.Identifier(role)))
        db.execute((ROOT / "supabase/migrations/202605210001_foundation_migration_log.sql").read_text(encoding="utf-8"))
        private = (ROOT / "supabase/migrations/202607170002_create_charlie_private_executive_interface.sql").read_text(encoding="utf-8")
        db.execute(private.split("insert into public.charlie_delegation_policies")[0])
        db.execute((ROOT / "supabase/migrations/202612040001_create_charlie_admin_work_items.sql").read_text(encoding="utf-8"))
        executive = (ROOT / "supabase/migrations/202607170001_create_charlie_executive_control_plane.sql").read_text(encoding="utf-8")
        outbox = executive.split("create table if not exists public.charlie_notification_outbox", 1)[1].split(";", 1)[0]
        db.execute("create table if not exists public.charlie_notification_outbox" + outbox)
        # These three test-owned tables are recreated from the exact final SQL.
        # No operation is permitted outside the guarded disposable database.
        db.execute("drop table if exists public.charlie_email_sources,app_private.charlie_gmail_oauth_states,app_private.charlie_gmail_connections")
        db.execute("delete from app_private.migration_log where migration_id='20261206112436_charlie_gmail_readonly_admin'")
        db.execute((ROOT / "supabase/migrations/20261206112436_charlie_gmail_readonly_admin.sql").read_text(encoding="utf-8"))


@pytest.fixture
def setup():
    import psycopg
    config = OAuthConfig("synthetic.apps.googleusercontent.com", "synthetic-secret",
                         "https://example.com" + CALLBACK_PATH, Fernet.generate_key().decode())
    with psycopg.connect(URL) as db:
        db.execute("truncate public.charlie_owner_bindings cascade")
        db.execute("truncate public.charlie_notification_outbox")
        db.execute("insert into public.charlie_owner_bindings(binding_id,telegram_user_id,telegram_chat_id) values ('OWNER','1','1'),('OTHER','2','2')")
        db.execute("insert into public.charlie_conversation_threads(thread_id,binding_id) values ('THREAD','OWNER'),('OTHERTHREAD','OTHER')")
    store.save_connection("OWNER", config, {"mailbox": MAILBOX, "scope": SCOPE,
                                          "refresh_ciphertext": "SYNTHETIC-CIPHERTEXT"}, database_url=URL)
    return config


def page(source=None):
    return {"threads": [source or snapshot()], "held": [], "deferred": [],
            "checkpoint": new_checkpoint({"historyId": "100"}), "coverage": {"remaining": "more_initial_queries"}}


def packet(source=None, *, urgent=False):
    source = source or snapshot()
    return {"success": True, "assessment": {**result(), "urgent": urgent,
        "evidence_message_ids": [source["latest_message_id"]]},
        "sources": [{"mailbox": MAILBOX, "thread_id": "t1", "sha256": source["source_sha256"]}],
        "agent": {"agent_id": "charlie-admin", "run_id": "ARUN-SYNTHETIC", "evidence_sufficient": True}}


def test_actual_bootstrap_is_readonly_same_transaction_and_preserves_stricter_values(setup):
    import psycopg
    def connect(_):
        return psycopg.connect(URL, options="-c statement_timeout=800 -c lock_timeout=500 -c idle_in_transaction_session_timeout=5000")
    with store.transaction(database_url=URL, connect_factory=connect, read_only=True) as cursor:
        cursor.execute("select current_setting('transaction_read_only'),current_setting('statement_timeout'),current_setting('lock_timeout'),current_setting('idle_in_transaction_session_timeout')")
        assert cursor.fetchone() == ('on', '800ms', '500ms', '5s')
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            cursor.execute("update public.charlie_owner_bindings set status='revoked'")


def test_oauth_state_is_session_config_owner_expiry_bound_and_single_use(setup):
    from urllib.parse import parse_qs
    pending = begin_authorization(setup)
    state = parse_qs(urlsplit(pending["authorization_url"]).query)["state"][0]
    session = hashlib.sha256(b"synthetic-session").hexdigest()
    store.store_authorization("OWNER", session, setup, pending, database_url=URL)
    for incorrect in ("0" * 64, "1" * 64):
        with pytest.raises(GmailError, match="expired_or_consumed"):
            store.consume_authorization(state, incorrect, setup, database_url=URL)
    owner, verifier = store.consume_authorization(state, session, setup, database_url=URL)
    assert owner == "OWNER" and verifier == pending["verifier_ciphertext"]
    with pytest.raises(GmailError, match="expired_or_consumed"):
        store.consume_authorization(state, session, setup, database_url=URL)


def test_single_cycle_claim_and_late_old_lease_refusal(setup):
    import psycopg
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: store.claim_cycle("OWNER", setup, database_url=URL), range(2)))
    assert sum(r is not None for r in results) == 1
    claim = next(r for r in results if r)
    with pytest.raises(GmailError, match="lease_lost"):
        store.finish_page("OWNER", "wrong", page(), database_url=URL)
    with psycopg.connect(URL) as db:
        db.execute("update app_private.charlie_gmail_connections set lease_until=now()-interval '1 second'")
    new = store.claim_cycle("OWNER", setup, database_url=URL)
    assert new and new["lease_id"] != claim["lease_id"]
    with pytest.raises(GmailError, match="lease_lost"):
        store.finish_page("OWNER", claim["lease_id"], page(), database_url=URL)


def test_same_thread_new_reply_replay_terminal_custody_and_immutable_evidence(setup):
    import psycopg
    claim = store.claim_cycle("OWNER", setup, database_url=URL)
    lease = claim["lease_id"]
    source = snapshot()
    store.finish_page("OWNER", lease, page(source), database_url=URL)
    first = store.save_assessment("OWNER", lease, source, packet(urgent=True), database_url=URL)
    store.finish_page("OWNER", lease, page(source), database_url=URL)
    replay = store.save_assessment("OWNER", lease, source, packet(urgent=True), database_url=URL)
    assert replay["status"] == "source_already_assessed"
    updated = copy.deepcopy(source)
    updated["latest_message_id"] = "m2"
    updated["messages"].append({**updated["messages"][0], "message_id": "m2"})
    updated["source_sha256"] = message_fingerprint(updated["messages"])
    store.finish_page("OWNER", lease, page(updated), database_url=URL)
    second = store.save_assessment("OWNER", lease, updated, packet(updated), database_url=URL)
    assert second["work_item_id"] == first["work_item_id"]
    with psycopg.connect(URL) as db:
        assert db.execute("select count(*) from public.charlie_admin_work_items").fetchone()[0] == 1
        assert db.execute("select count(*) from public.charlie_tool_executions").fetchone()[0] == 2
        assert db.execute("select count(*) from public.charlie_notification_outbox").fetchone()[0] == 1
        assert db.execute("select role from public.charlie_conversation_messages").fetchone()[0] == "tool"
        db.execute("update public.charlie_admin_work_items set status='done'")
    updated["messages"][-1]["body"] += " A later genuine source change."
    updated["source_sha256"] = message_fingerprint(updated["messages"])
    store.finish_page("OWNER", lease, page(updated), database_url=URL)
    store.save_assessment("OWNER", lease, updated, packet(updated), database_url=URL)
    with psycopg.connect(URL) as db:
        assert db.execute("select status from public.charlie_admin_work_items").fetchone()[0] == "done"
        assert db.execute("select message_ids from public.charlie_email_sources").fetchone()[0] == ["m1", "m2"]
    assert store.email_brief("OTHER", database_url=URL)["status"] == "gmail_not_connected"


def test_source_page_and_checkpoint_rollback_together(setup):
    import psycopg
    lease = store.claim_cycle("OWNER", setup, database_url=URL)["lease_id"]
    invalid = page()
    invalid["held"] = [{"thread_id": None, "reason": "synthetic_failure"}]
    with pytest.raises(psycopg.errors.NotNullViolation):
        store.finish_page("OWNER", lease, invalid, database_url=URL)
    with psycopg.connect(URL) as db:
        assert db.execute("select count(*) from public.charlie_email_sources").fetchone()[0] == 0
        assert db.execute("select checkpoint from app_private.charlie_gmail_connections").fetchone()[0] == {}


def test_public_clients_have_no_table_or_column_access(setup):
    import psycopg
    with psycopg.connect(URL) as db:
        for relation in ("app_private.charlie_gmail_connections", "app_private.charlie_gmail_oauth_states", "public.charlie_email_sources"):
            assert db.execute("select relrowsecurity from pg_class where oid=%s::regclass", (relation,)).fetchone()[0]
            for role in ("anon", "authenticated"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
                    assert not db.execute("select has_table_privilege(%s,%s,%s)", (role, relation, privilege)).fetchone()[0]



def test_slow_first_sql_is_client_cancelled_and_connection_disposed(setup):
    import psycopg
    from time import monotonic
    raw = psycopg.connect(URL)
    class Cursor:
        def __enter__(self):
            self.cursor = raw.cursor()
            return self
        def __exit__(self, *args):
            return self.cursor.__exit__(*args)
        def execute(self, query, params=None):
            self.cursor.execute("select pg_sleep(8)")
            return self.cursor.execute(query, params)
        def __getattr__(self, name): return getattr(self.cursor, name)
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): return raw.__exit__(*args)
        def cursor(self): return Cursor()
        def __getattr__(self, name): return getattr(raw, name)
    began = monotonic()
    with pytest.raises((psycopg.Error, GmailError)):
        with store.transaction(database_url=URL, connect_factory=lambda _: Connection(), read_only=True):
            pytest.fail("Slow bootstrap must not reach caller work")
    assert monotonic() - began < 6
    assert raw.closed


def test_lease_expiring_during_assessment_rolls_back_all_evidence(setup, monkeypatch):
    from modules.charlie import admin_work
    import psycopg
    lease = store.claim_cycle("OWNER", setup, database_url=URL)["lease_id"]
    source = snapshot()
    store.finish_page("OWNER", lease, page(source), database_url=URL)
    real = admin_work.retain_email_assessment
    def expire(cursor, *args):
        result = real(cursor, *args)
        cursor.execute("update app_private.charlie_gmail_connections set lease_until=clock_timestamp()-interval '1 second'")
        return result
    monkeypatch.setattr(admin_work, "retain_email_assessment", expire)
    with pytest.raises(GmailError, match="lease_lost"):
        store.save_assessment("OWNER", lease, source, packet(urgent=True), database_url=URL)
    with psycopg.connect(URL) as db:
        for table in ("charlie_admin_work_items", "charlie_tool_executions", "charlie_owner_intents", "charlie_notification_outbox"):
            assert db.execute("select count(*) from public." + table).fetchone()[0] == 0
        assert db.execute("select status from public.charlie_email_sources").fetchone()[0] == "pending"



def test_held_retries_rotate_without_losing_new_pending_priority(setup):
    import psycopg
    lease = store.claim_cycle("OWNER", setup, database_url=URL)["lease_id"]
    with psycopg.connect(URL) as db:
        for number in range(4):
            db.execute("""insert into public.charlie_email_sources
                (binding_id,mailbox,thread_id,status,hold_reason,latest_message_at,updated_at)
                values ('OWNER',%s,%s,'held',%s,%s::timestamptz,%s::timestamptz)""",
                (MAILBOX, f"held-{number}", "admin_model_budget_held" if number==3 else "gmail_large_thread_held",
                 "2026-12-06T10:00:00Z" if number<3 else "2026-11-01T10:00:00Z",
                 f"2000-01-01T00:00:0{number}Z"))
    first = store.pending_threads("OWNER", lease, database_url=URL)
    assert first == ["held-0","held-1","held-2"]
    for thread in first:
        store.hold_thread("OWNER",lease,thread,"gmail_large_thread_held",database_url=URL)
    second = store.pending_threads("OWNER",lease,database_url=URL)
    assert second[0]=="held-3"  # older recoverable hold cannot be monopolized
    with psycopg.connect(URL) as db:
        db.execute("""insert into public.charlie_email_sources
            (binding_id,mailbox,thread_id,status,latest_message_at)
            values ('OWNER',%s,'new-pending','pending','2026-12-06T11:00:00Z')""",(MAILBOX,))
    assert store.pending_threads("OWNER",lease,database_url=URL)[0]=="new-pending"
    seen=set()
    # With the finite pending page assessed, repeated held failures rotate every row.
    with psycopg.connect(URL) as db:
        db.execute("update public.charlie_email_sources set status='assessed' where thread_id='new-pending'")
    for _ in range(5):
        chosen=store.pending_threads("OWNER",lease,database_url=URL)
        seen.update(chosen)
        for thread in chosen:
            store.hold_thread("OWNER",lease,thread,"synthetic_remains_held",database_url=URL)
    assert seen=={f"held-{i}" for i in range(4)}


def test_thread_404_page_custody_rollback_and_same_source_recovery(setup):
    import psycopg
    from modules.charlie.email_sync import read_page
    from tests.test_charlie_email_sync import Client, message

    class Mixed(Client):
        def thread(self, tid):
            if tid in {"t1", "missing"}:
                raise GmailError("google_http_error", status=404)
            return super().thread(tid)

    def connection_state(db):
        return db.execute("""select checkpoint,last_coverage,lease_id,last_error_code,last_completed_at
            from app_private.charlie_gmail_connections where binding_id='OWNER'""").fetchone()

    def sources(db):
        return dict(db.execute("""select thread_id,to_jsonb(s) from public.charlie_email_sources s
            where binding_id='OWNER'""").fetchall())

    def history(db):
        return (db.execute("select to_jsonb(m) from public.charlie_conversation_messages m").fetchall(),
                db.execute("select to_jsonb(i) from public.charlie_owner_intents i").fetchall(),
                db.execute("select to_jsonb(t) from public.charlie_tool_executions t").fetchall())

    lease = store.claim_cycle("OWNER", setup, database_url=URL)["lease_id"]
    known = snapshot()
    seed = page(known)
    seed["checkpoint"]["phase"] = "history"
    store.finish_page("OWNER", lease, seed, database_url=URL)
    saved = store.save_assessment("OWNER", lease, known, packet(known), database_url=URL)
    with psycopg.connect(URL) as db:
        original, before, evidence = connection_state(db), sources(db), history(db)
        work = db.execute("select to_jsonb(w) from public.charlie_admin_work_items w").fetchall()
    assert len(work) == 1 and work[0][0]["work_item_id"] == saved["work_item_id"]
    assert all(len(rows) == 1 for rows in evidence)
    entries = [{"message": {"id": mid, "threadId": tid}}
               for mid, tid in [("m1", "t1"), ("mx", "missing"), ("m2", "t2")]]
    mixed = read_page(Mixed([{"historyId": "201", "history": [{"messagesAdded": entries}]}],
                            {"t2": {"id": "t2", "messages": [message("m2", "t2")]}}), original[0])
    assert mixed["checkpoint"]["history_id"] == "201"
    with pytest.raises(GmailError, match="lease_lost"):
        store.finish_page("OWNER", "lost", mixed, database_url=URL)
    broken = copy.deepcopy(mixed)
    broken["held"].append({"thread_id": None, "reason": "synthetic_failure"})
    with pytest.raises(psycopg.errors.NotNullViolation):
        store.finish_page("OWNER", lease, broken, database_url=URL)
    with psycopg.connect(URL) as db:
        assert connection_state(db) == original and sources(db) == before

    store.finish_page("OWNER", lease, mixed, database_url=URL)
    with psycopg.connect(URL) as db:
        assert connection_state(db)[:2] == (mixed["checkpoint"], mixed["coverage"])
        rows = sources(db)
        assert rows["t2"]["source_sha256"] == mixed["threads"][0]["source_sha256"]
        assert rows["t2"]["status"] == "pending"
        for tid in ("t1", "missing"):
            assert rows[tid]["status"] == "held" and rows[tid]["hold_reason"] == "gmail_thread_unavailable"
        for key in ("latest_message_id", "latest_message_at", "source_sha256", "work_item_id", "last_assessed_at"):
            assert rows["missing"][key] is None
            assert rows["t1"][key] == before["t1"][key]
        assert rows["missing"]["assessment"] == {} and rows["missing"]["message_ids"] == []
        assert rows["t1"]["assessment"] == before["t1"]["assessment"]
        assert rows["t1"]["message_ids"] == before["t1"]["message_ids"]
        assert db.execute("select to_jsonb(w) from public.charlie_admin_work_items w").fetchall() == work
        assert history(db) == evidence
    coverage = store.finish_cycle("OWNER", lease, database_url=URL)
    assert coverage["held_threads"] == 2 and coverage["pending_threads"] == 1
    assert coverage["scope_complete"] is False
    with psycopg.connect(URL) as db:
        state = connection_state(db)
        assert state[:4] == (mixed["checkpoint"], coverage, None, "") and state[4] is not None
        # Only this disposable fixture advances its synthetic account to the next due cycle.
        db.execute("update app_private.charlie_gmail_connections set next_cycle_at=now() where binding_id='OWNER'")
    later = store.claim_cycle("OWNER", setup, database_url=URL)["lease_id"]
    replay = read_page(Client([{"historyId": "301", "history": [{"labelsAdded": [entries[0]]}]}]),
                       mixed["checkpoint"])
    assert replay["coverage"]["scope_complete"] is True
    assert replay["threads"][0]["source_sha256"] == known["source_sha256"]
    store.finish_page("OWNER", later, replay, database_url=URL)
    assert "t1" in store.pending_threads("OWNER", later, database_url=URL)
    recovered = store.save_assessment("OWNER", later, replay["threads"][0], packet(known), database_url=URL)
    assert recovered["work_item_id"] == saved["work_item_id"]
    later_coverage = store.finish_cycle("OWNER", later, database_url=URL)
    assert later_coverage["held_threads"] == 1 and later_coverage["scope_complete"] is False
    with psycopg.connect(URL) as db:
        current = sources(db)["t1"]
        assert current["status"] == "assessed" and current["hold_reason"] == ""
        assert current["source_sha256"] == known["source_sha256"] and history(db) == evidence



def _record_real_owner_completion(work_id, serial):
    """Actual ordinary planned-intent + succeeded tool producer, not guessed JSON."""
    from modules.charlie import admin_work,private_store
    owner_message='SYNTHETIC-COMPLETION-'+str(serial)
    import psycopg
    with psycopg.connect(URL) as db:
        db.execute("insert into public.charlie_conversation_messages(message_id,thread_id,role,content) values (%s,'THREAD','owner','complete the exact synthetic item')",(owner_message,))
    result,code=admin_work.complete_work_item('OWNER',work_id,database_url=URL)
    assert code==200 and result['status']=='work_item_completed' and 'binding_id' not in result['work_item']
    intent,_=private_store.record_intent('THREAD',owner_message,{'type':'complete_admin_work_item','confidence':1,
        'args':{'work_item_id':work_id},'risk_flags':[]},database_url=URL)
    execution,_=private_store.record_tool_execution(intent['intent_id'],'admin_work_complete','owner_explicit',
        {'work_item_id':work_id},result,database_url=URL)
    return result,execution['execution_id']


def test_genuine_material_reopens_done_from_immutable_actual_completion_not_coalesced_column(setup):
    import psycopg
    from datetime import datetime,timezone
    from modules.charlie.email_sync import message_fingerprint
    source=snapshot()
    claim=store.claim_cycle('OWNER',setup,database_url=URL);lease=claim['lease_id']
    store.finish_page('OWNER',lease,page(source),database_url=URL)
    saved=store.save_assessment('OWNER',lease,source,packet(source),database_url=URL)
    store.finish_cycle('OWNER',lease,database_url=URL)
    work=saved['work_item_id']
    initial_completed=None
    for serial in (1,2):
        closed,execution=_record_real_owner_completion(work,serial)
        closed_time=datetime.fromisoformat(closed['work_item']['updated_at'])
        with psycopg.connect(URL) as db:
            recorded=db.execute("select completed_at from public.charlie_admin_work_items where work_item_id=%s",(work,)).fetchone()[0]
            if initial_completed is None:initial_completed=recorded
            else:assert recorded==initial_completed  # Existing completed_at ABI remains byte-exact.
            db.execute("update app_private.charlie_gmail_connections set next_cycle_at=now()-interval '1 second'")
        new=copy.deepcopy(source)
        new['messages'].append({**new['messages'][0],'message_id':'synthetic-new-inbound-'+str(serial),
            'outbound':False,'internal_date':max(int(datetime.now(timezone.utc).timestamp()*1000),int(closed_time.timestamp()*1000)+1)})
        new['latest_message_id']=new['messages'][-1]['message_id'];new['source_sha256']=message_fingerprint(new['messages'])
        claim=store.claim_cycle('OWNER',setup,database_url=URL);lease=claim['lease_id']
        store.finish_page('OWNER',lease,page(new),database_url=URL);store.save_assessment('OWNER',lease,new,packet(new),database_url=URL)
        store.finish_cycle('OWNER',lease,database_url=URL)
        with psycopg.connect(URL) as db:
            status,evidence=db.execute("select status,evidence from public.charlie_admin_work_items where work_item_id=%s",(work,)).fetchone()
            assert status=='waiting_owner' and evidence['email_reopen']['completion_execution_id']==execution
            assert evidence['email_reopen']['business_completed'] is False
        source=new


def test_cancelled_or_unproved_done_never_reopens_from_age_note_or_same_membership(setup):
    import psycopg
    from modules.charlie.email_sync import message_fingerprint
    claim=store.claim_cycle('OWNER',setup,database_url=URL);lease=claim['lease_id'];source=snapshot()
    store.finish_page('OWNER',lease,page(source),database_url=URL);saved=store.save_assessment('OWNER',lease,source,packet(source),database_url=URL)
    for terminal in ('done','cancelled'):
        with psycopg.connect(URL) as db:
            db.execute("update public.charlie_admin_work_items set status=%s,completion_note='synthetic owner assertion' where work_item_id=%s",(terminal,saved['work_item_id']))
        changed=copy.deepcopy(source);changed['messages'][0]['labels']=['INBOX','UNREAD']
        changed['messages'][0]['body']+=' Same message identity, older retained evidence.'
        changed['source_sha256']=message_fingerprint(changed['messages'])
        store.finish_page('OWNER',lease,page(changed),database_url=URL);store.save_assessment('OWNER',lease,changed,packet(changed),database_url=URL)
        with psycopg.connect(URL) as db:
            assert db.execute("select status from public.charlie_admin_work_items where work_item_id=%s",(saved['work_item_id'],)).fetchone()[0]==terminal
        source=changed


def test_current_canonical_irrelevance_blocks_automatic_notification_without_closing(setup):
    import json
    import psycopg
    from modules.charlie.private_store import stable_id
    claim=store.claim_cycle('OWNER',setup,database_url=URL);lease=claim['lease_id'];source=snapshot()
    store.finish_page('OWNER',lease,page(source),database_url=URL);saved=store.save_assessment('OWNER',lease,source,packet(source),database_url=URL)
    store.finish_cycle('OWNER',lease,database_url=URL)
    work=saved['work_item_id'];owner_message=stable_id('MSG','THREAD','owner','synthetic-irrelevant','synthetic not relevant')
    with psycopg.connect(URL) as db:
        status,updated,run=db.execute("select status,updated_at,worker_run_id from public.charlie_admin_work_items where work_item_id=%s",(work,)).fetchone()
        version=store.email_feedback_version('OWNER',work,source['source_sha256'],status,updated,run)
        db.execute("insert into public.charlie_conversation_messages(message_id,thread_id,role,content) values (%s,'THREAD','owner','synthetic not relevant')",(owner_message,))
        args={'work_item_id':work,'source_sha256':source['source_sha256'],'version':version,'kind':'irrelevant','note':''}
        # Exact executed feedback producer shape; no delivery or owner UI is implied.
        db.execute("""insert into public.charlie_owner_intents(intent_id,thread_id,owner_message_id,intent_type,confidence,args_json,risk_flags_json,status,completed_at)
            values (%s,'THREAD',%s,'email_owner_feedback_v1',1,%s::jsonb,'[]'::jsonb,'executed',now())""",
            (stable_id('INT','email_feedback','OWNER',owner_message,work),owner_message,json.dumps(args)))
    assert store.queue_morning_brief('OWNER','day','untrusted',database_url=URL)['queued']==0
    brief=store.email_brief('OWNER',database_url=URL)
    assert brief['open_total']==1 and brief['items'][0]['status']=='waiting_owner'



def test_current_done_epoch_survives_held_reassessment_until_delayed_receipt2(setup):
    import psycopg
    from datetime import datetime,timezone
    from modules.charlie import admin_work,private_store
    from modules.charlie.email_sync import message_fingerprint
    def retain(source):
        with psycopg.connect(URL) as db:
            db.execute("update app_private.charlie_gmail_connections set next_cycle_at=now()-interval '1 second'")
        lease=store.claim_cycle('OWNER',setup,database_url=URL)['lease_id']
        store.finish_page('OWNER',lease,page(source),database_url=URL)
        saved=store.save_assessment('OWNER',lease,source,packet(source),database_url=URL)
        store.finish_cycle('OWNER',lease,database_url=URL)
        return saved
    def inbound(previous,mid,after):
        value=copy.deepcopy(previous)
        value['messages'].append({**value['messages'][0],'message_id':mid,'outbound':False,
            'internal_date':max(int(datetime.now(timezone.utc).timestamp()*1000),int(after.timestamp()*1000)+1)})
        value['latest_message_id']=mid;value['source_sha256']=message_fingerprint(value['messages'])
        return value
    source0=snapshot();work=retain(source0)['work_item_id']
    done1,receipt1=_record_real_owner_completion(work,'epoch-one')
    closed1=datetime.fromisoformat(done1['work_item']['updated_at'])
    source1=inbound(source0,'synthetic-after-close-one',closed1);retain(source1)
    with psycopg.connect(URL) as db:
        assert db.execute("select status from public.charlie_admin_work_items where work_item_id=%s",(work,)).fetchone()[0]=='waiting_owner'
        db.execute("insert into public.charlie_conversation_messages(message_id,thread_id,role,content) values ('SYNTHETIC-CLOSE-TWO','THREAD','owner','complete exact synthetic item again')")
    # Actual normal producer order. The second tool receipt is deliberately delayed.
    args={'work_item_id':work}
    intent2,_=private_store.record_intent('THREAD','SYNTHETIC-CLOSE-TWO',
        {'type':'complete_admin_work_item','confidence':1,'args':args,'risk_flags':[]},database_url=URL)
    done2,code=admin_work.complete_work_item('OWNER',work,database_url=URL)
    assert code==200 and done2['status']=='work_item_completed'
    closed2=datetime.fromisoformat(done2['work_item']['updated_at'])
    old=copy.deepcopy(source1);old['messages'][0]['labels']=['INBOX','STARRED']
    old['source_sha256']=message_fingerprint(old['messages']);retain(old)
    with psycopg.connect(URL) as db:
        status,version=db.execute("select status,updated_at from public.charlie_admin_work_items where work_item_id=%s",(work,)).fetchone()
        assert status=='done' and version==closed2  # Holding does not erase receipt2's actual version.
        assert db.execute("select count(*) from public.charlie_tool_executions where tool_name='admin_work_complete'").fetchone()[0]==1
    receipt2,_=private_store.record_tool_execution(intent2['intent_id'],'admin_work_complete','owner_explicit',args,done2,database_url=URL)
    source2=inbound(old,'synthetic-after-close-two',closed2);retain(source2)
    with psycopg.connect(URL) as db:
        status,version,evidence=db.execute("select status,updated_at,evidence from public.charlie_admin_work_items where work_item_id=%s",(work,)).fetchone()
        assert status=='waiting_owner' and version>closed2
        assert evidence['email_reopen']['completion_execution_id']==receipt2['execution_id']
        assert evidence['email_reopen']['completion_execution_id']!=receipt1
        before=(version,evidence)
    # Same source replay is not another reopen or fabricated completion.
    retain(source2)
    with psycopg.connect(URL) as db:
        assert db.execute("select updated_at,evidence from public.charlie_admin_work_items where work_item_id=%s",(work,)).fetchone()==before
        assert db.execute("select count(*) from public.charlie_admin_work_items").fetchone()[0]==1
