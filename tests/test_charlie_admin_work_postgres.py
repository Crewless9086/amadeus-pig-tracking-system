"""Real ledger transactions and multi-turn ingress on an explicitly disposable DB."""
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from modules.charlie import admin_work as ledger
from modules.charlie.private_runtime import handle_private_telegram_webhook
from tests.test_charlie_private_runtime import ENV, HEADERS, payload

URL = os.environ.get("CHARLIE_ADMIN_TEST_DATABASE_URL", "")
ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(URL, "CHARLIE_ADMIN_TEST_DATABASE_URL not configured")
class CharlieAdminPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        target = urlparse(URL)
        if target.hostname not in {"localhost", "127.0.0.1"} or target.path != "/charlie_phase_one_test":
            raise AssertionError("refusing non-disposable database")
        cls.psycopg = psycopg
        with psycopg.connect(URL) as db:
            for role in ("anon", "authenticated", "service_role"):
                if not db.execute("select 1 from pg_roles where rolname=%s", (role,)).fetchone():
                    db.execute(psycopg.sql.SQL("create role {} nologin").format(psycopg.sql.Identifier(role)))
            db.execute((ROOT / "supabase/migrations/202605210001_foundation_migration_log.sql").read_text())
            # Use the production tables verbatim; policy seed belongs to the CORE migration.
            private = (ROOT / "supabase/migrations/202607170002_create_charlie_private_executive_interface.sql").read_text()
            db.execute(private.split("insert into public.charlie_delegation_policies")[0])
            db.execute((ROOT / "supabase/migrations/202612040001_create_charlie_admin_work_items.sql").read_text())

    def setUp(self):
        with self.psycopg.connect(URL) as db:
            db.execute("truncate public.charlie_owner_bindings cascade")
            db.execute("insert into public.charlie_owner_bindings(binding_id,telegram_user_id,telegram_chat_id) values ('OWNER','1','1'),('OTHER','2','2')")
            db.execute("insert into public.charlie_conversation_threads(thread_id,binding_id) values ('THREAD','OWNER'),('OTHERTHREAD','OTHER')")
            db.execute("insert into public.charlie_conversation_messages(message_id,thread_id,role) values ('SOURCE','THREAD','owner'),('OTHERMSG','OTHERTHREAD','owner'),('BOTMSG','THREAD','charlie')")

    def create(self, source="SOURCE", owner="OWNER"):
        return ledger.create_work_item(owner, source, "Review release", assigned_agent="charlie-release-auditor", database_url=URL)

    def result(self, *, passed=True):
        return {"success": True, "release_gate_passed": passed, "direct_answer": "Scope reviewed",
                "sources": [{"url": "https://api.github.com/verified"}],
                "freshness": {"mode": "live"}, "confidence": .99,
                "agent": {"agent_id": "charlie-release-auditor", "run_id": "RUN-1", "evidence_sufficient": True}}

    def save(self, item, claim, *, passed=True):
        return ledger.record_worker_result("OWNER", item, agent_id="charlie-release-auditor",
            result=self.result(passed=passed), verified=True, expected_run_id=claim, database_url=URL)

    def test_source_owner_and_role_are_enforced(self):
        for source, owner in (("OTHERMSG", "OWNER"), ("SOURCE", "OTHER"), ("BOTMSG", "OWNER")):
            self.assertEqual(self.create(source, owner)[1], 409)
        created, code = self.create()
        self.assertEqual(code, 201)
        duplicate, code = self.create()
        self.assertEqual(code, 200)
        self.assertEqual(created["work_item"]["work_item_id"], duplicate["work_item"]["work_item_id"])
        self.assertEqual(ledger.get_work_item("OTHER", created["work_item"]["work_item_id"], database_url=URL)[1], 404)

    def test_concurrent_claim_and_stale_result_preserve_verified_completion(self):
        item = self.create()[0]["work_item"]["work_item_id"]
        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(lambda _: ledger.claim_worker_run("OWNER", item, database_url=URL), range(2)))
        self.assertEqual(sorted(code for _, code in attempts), [200, 409])
        claim = next(body["run_claim"] for body, code in attempts if code == 200)
        self.assertEqual(self.save(item, "wrong")[1], 409)
        self.assertEqual(self.save(item, claim)[1], 200)
        self.assertEqual(self.save(item, claim, passed=False)[1], 409)
        self.assertEqual(ledger.get_work_item("OWNER", item, database_url=URL)[0]["work_item"]["status"], "done")
        self.assertEqual(ledger.claim_worker_run("OWNER", item, database_url=URL)[1], 409)

    def test_failed_source_is_retryable_on_same_item_and_card_is_version_bound(self):
        item = self.create()[0]["work_item"]["work_item_id"]
        first = ledger.claim_worker_run("OWNER", item, database_url=URL)[0]
        saved = self.save(item, first["run_claim"], passed=False)[0]["work_item"]
        self.assertEqual(saved["status"], "waiting_external")
        version = ledger.work_version(saved)
        self.assertEqual(ledger.claim_worker_run("OWNER", item, expected_version="stale", database_url=URL)[1], 409)
        second = ledger.claim_worker_run("OWNER", item, expected_version=version, database_url=URL)[0]
        self.assertEqual(self.save(item, second["run_claim"])[1], 200)
        self.assertEqual(ledger.claim_worker_run("OWNER", item, expected_version=version, database_url=URL)[1], 409)

    def test_cancelled_and_running_items_cannot_be_closed_by_late_owner_completion(self):
        item = self.create()[0]["work_item"]["work_item_id"]
        ledger.claim_worker_run("OWNER", item, database_url=URL)
        self.assertEqual(ledger.complete_work_item("OWNER", item, database_url=URL)[1], 409)
        with self.psycopg.connect(URL) as db:
            db.execute("update public.charlie_admin_work_items set status='cancelled' where work_item_id=%s", (item,))
        self.assertEqual(ledger.complete_work_item("OWNER", item, database_url=URL)[1], 409)

    def test_large_json_is_preserved_without_invalid_truncation(self):
        item = self.create()[0]["work_item"]["work_item_id"]
        claim = ledger.claim_worker_run("OWNER", item, database_url=URL)[0]["run_claim"]
        result = self.result()
        result["facts"] = [{"detail": "evidence" * 2500}]
        saved, code = ledger.record_worker_result("OWNER", item, agent_id="charlie-release-auditor",
            result=result, verified=True, expected_run_id=claim, database_url=URL)
        self.assertEqual(code, 200)
        self.assertEqual(saved["work_item"]["worker_result"]["facts"], result["facts"])

    def test_private_multiturn_journey_replay_retry_card_and_later_status(self):
        sent = []
        def sender(chat, text, **kwargs):
            sent.append((chat, text, kwargs))
            return {"success": True, "status": "sent"}, 200
        # Real planner and transactions; provider/model HTTP responses are synthetic.
        journey_env = {**ENV, "CHARLIE_LLM_ENABLED": "1", "CHARLIE_LLM_MODEL": "gpt-4.1-mini", "OPENAI_API_KEY": "synthetic"}
        def semantic(request, **kwargs):
            prompt = json.loads(json.loads(request.data)["messages"][-1]["content"])
            text = prompt["owner_text"]
            if text.startswith("Review PR"):
                plan = {"type": "create_admin_work_item", "args": {"worker_type": "release_pr_scope_review"},
                    "administrative_meaning": {"speech_act": "request", "polarity": "affirmative", "conditional": False, "desired_state": "create"}}
            elif text == "my completed work":
                plan = {"type": "read_admin_work_items", "args": {"include_closed": True}}
            else:
                plan = {"type": "read_admin_work_item", "args": {"work_item_id": prompt["admin_target"]["work_item_id"]}}
            plan.update(confidence=.99, risk_flags=[])
            class Response:
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def read(self): return json.dumps({"choices": [{"message": {"content": json.dumps(plan)}}]}).encode()
            return Response()
        from modules.agents.charlie_release_auditor import REQUIRED_FILES
        meta = {"number": 1498, "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40,
                "repo": {"full_name": "Crewless9086/amadeus-pig-tracking-system"}}, "changed_files": len(REQUIRED_FILES)}
        failed = True
        def source(url, headers, **kwargs):
            if failed:
                raise OSError("temporary source outage")
            return json.dumps([{"filename": name} for name in REQUIRED_FILES] if "/files?" in url else meta)
        with patch.dict(os.environ, {"DATABASE_URL": URL}), patch("modules.agents.charlie_release_auditor._get_text", side_effect=source), patch("modules.charlie.private_planner.budgeted_urlopen", side_effect=semantic) as semantic_call:
            first = payload("first", "Review PR #1498 against the CHARLIE Render release")
            self.assertEqual(handle_private_telegram_webhook(first, HEADERS, environ=journey_env, sender=sender)[1], 200)
            self.assertIn("waiting_external", sent[-1][1])
            card = sent[-1][2]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertLessEqual(len(card.encode()), 64)
            with self.psycopg.connect(URL) as db:
                item = db.execute("select work_item_id from public.charlie_admin_work_items").fetchone()[0]
            self.assertEqual(handle_private_telegram_webhook(first, HEADERS, environ=journey_env, sender=sender)[0]["status"], "duplicate_update_ignored")
            failed = False
            callback = {"update_id": "retry", "callback_query": {"id": "decision1", "from": {"id": 10},
                        "message": {"chat": {"id": 10, "type": "private"}}, "data": card}}
            handle_private_telegram_webhook(callback, HEADERS, environ=journey_env, sender=sender, callback_answerer=lambda *a, **k: ({}, 200))
            self.assertIn("| done |", sent[-1][1])
            handle_private_telegram_webhook(payload("later", f"Is {item} done?"), HEADERS, environ=journey_env, sender=sender)
            self.assertIn("| done |", sent[-1][1])
            handle_private_telegram_webhook(payload("context", "What happens next"), HEADERS, environ=journey_env, sender=sender)
            self.assertIn(item, sent[-1][1])
            handle_private_telegram_webhook(payload("all", "my completed work"), HEADERS, environ=journey_env, sender=sender)
            self.assertIn(item, sent[-1][1])
            callback["update_id"] = "stale-decision"
            callback["callback_query"]["id"] = "decision2"
            response = handle_private_telegram_webhook(callback, HEADERS, environ=journey_env, sender=sender, callback_answerer=lambda *a, **k: ({}, 200))
            self.assertEqual(response[0]["action_status_code"], 409)
            denied = payload("intruder", "Review PR #1498")
            denied["message"]["from"]["id"] = 11
            self.assertEqual(handle_private_telegram_webhook(denied, HEADERS, environ=journey_env, sender=sender)[0]["status"], "unauthorized_update_ignored")
            self.assertEqual(semantic_call.call_count, 4)
            with self.psycopg.connect(URL) as db:
                self.assertEqual(db.execute("select count(*) from public.charlie_admin_work_items").fetchone()[0], 1)
                self.assertEqual(db.execute("select count(*) from public.charlie_tool_executions where tool_name like 'agent.charlie-release-auditor.%'").fetchone()[0], 2)

    def test_private_table_has_rls_and_no_public_client_privileges(self):
        with self.psycopg.connect(URL) as db:
            self.assertTrue(db.execute("select relrowsecurity from pg_class where oid='public.charlie_admin_work_items'::regclass").fetchone()[0])
            for role in ("anon", "authenticated"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    self.assertFalse(db.execute("select has_table_privilege(%s,'public.charlie_admin_work_items',%s)", (role, privilege)).fetchone()[0])
