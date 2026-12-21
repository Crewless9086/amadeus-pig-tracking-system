"""Actual three owning modules with synthetic dependencies and SQL state.

No PostgreSQL, provider, credential, real environment or network is consulted.
The cursor verifies the bounded SQL contract and models canonical producer rows;
this is not native PostgreSQL or current production-authority qualification.
"""
import copy
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import types
import unittest
from unittest.mock import patch
import urllib.request
import uuid
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
SOURCE = {name: compile((ROOT / "modules/charlie" / (name + ".py")).read_bytes(),
                       str(ROOT / "modules/charlie" / (name + ".py")), "exec")
          for name in ("admin_work", "email_store", "private_briefing")}
NOW = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)
MAILBOX = "charlnieuwendyk@gmail.com"
WORK = "AWI-" + "A" * 20
OWNER_MESSAGE = "MSG-" + "B" * 20


def stable_id(prefix, *parts):
    # Fixed synthetic dependency uses the existing canonical stable-ID recipe.
    return prefix + "-" + hashlib.sha256(":".join(str(p or "") for p in parts).encode()).hexdigest()[:20].upper()


def forbidden(*args, **kwargs):
    raise AssertionError("forbidden_external_io")


class Database:
    def __init__(self):
        self.binding, self.thread, self.chat = "OWNER-TEST", "THREAD-TEST", "12345"
        self.work, self.source, self.updated, self.run = WORK, "b" * 64, NOW, "RUN-TEST"
        self.status, self.source_status = "waiting_external", "assessed"
        self.active, self.thread_count = True, 1
        self.assessment = {"summary": "Synthetic supplier update", "next_action": "Read the retained update",
            "presentation": {"version": "email_presentation_v1", "sender": "Synthetic supplier",
                "subject": "Synthetic delivery update", "message_id": "gmail-message"}}
        self.intents, self.sql, self.transactions = {}, [], []
        self.owner_messages = {OWNER_MESSAGE}
        self.work_snapshot = None
        self.force_projection_rows = None
        self.saved_context = {"commitments": []}
        self.goal = ("GOAL-TEST", "Retained email review", "active", 80, "Review current evidence",
                     "email", ["Real observed result"], ["Preserve working state"])

    def work_row(self):
        return (self.work, self.binding, "Synthetic delivery update", "Synthetic details", self.status,
                "charlie-admin", "Read the retained update", None, NOW, self.updated,
                {}, {"write_authority": False}, self.run)

    def resolved_row(self):
        return (self.work, self.status, self.updated, self.run, "Read the retained update", None,
                self.source, self.assessment, "Synthetic delivery update")

    def brief_row(self):
        return (self.work, "Synthetic delivery update", self.status, "Read the retained update",
                "gmail-thread", None, self.source, self.assessment, self.updated, self.run)

    def projection_rows(self, params):
        if self.force_projection_rows is not None:
            return copy.deepcopy(self.force_projection_rows)
        if (params["binding"] != self.binding or not self.active or self.thread_count != 1
                or self.work not in params["work_ids"] or self.source_status != "assessed"):
            return []
        result = []
        for identity, value in sorted(self.intents.items(), reverse=True):
            thread, message, intent_type, args, status = value["saved"]
            if (thread != self.thread or message not in self.owner_messages
                    or intent_type != "email_owner_feedback_v1" or status != "executed"
                    or value.get("risk_flags", []) != [] or value.get("confidence", 1) != 1
                    or args.get("work_item_id") != self.work or args.get("source_sha256") != self.source):
                continue
            result.append((self.work, self.binding, self.thread, self.source, self.status,
                self.updated, self.run, identity, message, args, value["completed_at"]))
        return result[:6]

    @contextmanager
    def transaction(self, **kwargs):
        self.transactions.append(dict(kwargs))
        before = copy.deepcopy(self.intents)
        try:
            yield Cursor(self)
        except BaseException:
            self.intents = before
            raise


class Cursor:
    def __init__(self, db):
        self.db, self.value = db, None

    def __enter__(self): return self
    def __exit__(self, *args): return False

    def execute(self, query, params=None):
        q = " ".join(query.split())
        self.db.sql.append((q, copy.deepcopy(params)))
        if q.startswith("with current_owner"):
            required = ("b.status='active'", "t.status='active'", "(select count(*) from current_owner)=1",
                "f.status='executed'", "f.intent_type='email_owner_feedback_v1'", "f.confidence=1",
                "f.risk_flags_json='[]'::jsonb", "f.completed_at is not null", "om.role='owner'",
                "om.thread_id=f.thread_id", "w.assigned_agent='charlie-admin'", "s.status='assessed'",
                "s.mailbox='charlnieuwendyk@gmail.com'", "m.role='tool'", "m.metadata_json->>'source'='gmail'",
                "m.metadata_json->>'mailbox'=s.mailbox", "m.metadata_json->>'thread_id'=s.thread_id",
                "f.args_json->>'source_sha256'=s.source_sha256", "f.args_json->>'work_item_id'=w.work_item_id",
                "limit 6", "limit %(row_limit)s")
            assert all(value in q for value in required), "Missing owner/source/producer/bound predicate"
            assert params["row_limit"] == len(params["work_ids"]) * 6
            assert "w.status=" not in q and "w.status in" not in q, "Historical notes must survive work-state changes"
            self.value = self.db.projection_rows(params)
        elif q.startswith("select b.binding_id"):
            self.value = ((self.db.binding, self.db.thread, self.db.chat)
                if self.db.active and params["binding"] == self.db.binding and params["chat"] == self.db.chat else None)
        elif "union all" in q:
            descriptor = {"work_item_id": self.db.work, "source_sha256": self.db.source,
                "version": self.db.version()}
            self.value = [([descriptor], {"telegram_message_id": 987,
                "telegram_chat_id": self.db.chat, "telegram_date": 1893585600})]
        elif q.startswith("select s.source_sha256"):
            self.value = (self.db.source,)
        elif q.startswith("select w.work_item_id,w.status"):
            self.value = self.db.resolved_row()
        elif q.startswith("select message_id"):
            self.value = (params["message"],) if params["message"] in self.db.owner_messages else None
        elif q.startswith("insert into public.charlie_owner_intents"):
            assert "on conflict(intent_id) do nothing" in q
            identity = params["id"]
            created = identity not in self.db.intents
            if created:
                self.db.intents[identity] = {"saved": (params["thread"], params["message"],
                    "email_owner_feedback_v1", json.loads(params["args"]), "executed"), "completed_at": NOW}
            self.value = (identity,) if created else None
        elif q.startswith("select thread_id,owner_message_id,intent_type"):
            self.value = self.db.intents[params["id"]]["saved"]
        elif q.startswith("select work_item_id,binding_id,title"):
            rows = ([self.db.work_row()] if params["binding"] == self.db.binding
                    and ("id" in params or params.get("closed") or self.db.status not in {"done", "cancelled"}) else [])
            self.value = (rows[0] if rows else None) if "id" in params else rows
        elif q.startswith("select status,last_started_at"):
            self.value = ("connected", NOW, NOW, NOW, "", {"remaining": "More pages pending"})
        elif q.startswith("select status,count(*)"):
            self.value = [(self.db.source_status, 1)]
        elif q.startswith("select w.work_item_id,w.title"):
            self.value = [self.db.brief_row()] if self.db.source_status == "assessed" else []
        elif q.startswith("select count(*),count(*) filter"):
            self.value = (1, int(self.db.source_status == "assessed"))
        elif q.startswith("select count(*) from public.charlie_notification_outbox"):
            self.value = (0,)
        elif q.startswith("select event_type,status,payload_json"):
            self.value = None
        elif q.startswith("update public.charlie_control_commands"):
            assert "cycle_deadline_at>clock_timestamp()" in q
            assert "lease_until>clock_timestamp()" in q
            self.value = (params["command"],)
        elif q.startswith("select open_context_json"):
            self.value = (copy.deepcopy(self.db.saved_context),)
        elif q.startswith("select goal_id,title,status,priority"):
            self.value = [self.db.goal]
        elif q.startswith("update public.charlie_conversation_threads set open_context_json"):
            self.db.saved_context = json.loads(params["context"])
            self.value = (self.db.thread,)
        else:
            raise AssertionError("Unexpected SQL in synthetic fixture: " + q[:150])

    def fetchone(self): return copy.deepcopy(self.value)
    def fetchall(self): return copy.deepcopy(self.value)


class Connection:
    def __init__(self, db): self.db = db
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def cursor(self): return Cursor(self.db)


class Guard:
    def __call__(self): return True
    def remaining_seconds(self): return 80


class FeedbackProjectionTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        package = types.ModuleType("modules"); package.__path__ = []
        charlie = types.ModuleType("modules.charlie"); charlie.__path__ = []
        mission = types.ModuleType("modules.charlie.mission_store")
        mission._connect, mission._database_url = forbidden, forbidden
        private = types.ModuleType("modules.charlie.private_store"); private.stable_id = stable_id
        gmail = types.ModuleType("modules.charlie.gmail_client")
        gmail.MAILBOX, gmail.SCOPE, gmail.GmailError = MAILBOX, "gmail.readonly", RuntimeError
        executive = types.ModuleType("modules.charlie.private_executive")
        def plan(text, intent, context, **kwargs):
            capability = intent["type"]
            resource = "gmail_mailbox:" + MAILBOX if capability == "read_email_admin" else "admin_work:" + kwargs.get("binding_id", self.db.binding)
            return {"plan": {"synthetic": True}, "resource_id": resource}
        executive.build_schedulable_read = plan
        executive.build_executive_plan = plan
        executive.compose_executive_reply = forbidden
        executive.run_executive_plan = forbidden
        executive.CEO_SCHEDULABLE_READ_RESOURCES = {"read_email_admin": "gmail_mailbox:" + MAILBOX}
        executive.reconcile_ceo_portfolio = lambda goals, commitments, work, **kwargs: {
            "goals": goals, "commitments": commitments, "scope_complete": kwargs["scope_complete"],
            "observed_at": kwargs["observed_at"]}
        executive.render_ceo_portfolio = lambda portfolio: ["Synthetic canonical portfolio renderer"]
        stubs = {m.__name__: m for m in (package, charlie, mission, private, gmail, executive)}
        self.stack.enter_context(patch.dict(sys.modules, stubs))
        for target in ("builtins.open", "pathlib.Path.open", "pathlib.Path.read_bytes", "pathlib.Path.read_text",
                       "socket.socket", "subprocess.Popen", "subprocess.run", "urllib.request.urlopen", "os.getenv"):
            self.stack.enter_context(patch(target, side_effect=forbidden))
        self.stack.enter_context(patch.dict(os.environ, {}, clear=True))
        for name in ("email_store", "admin_work", "private_briefing"):
            module = types.ModuleType("modules.charlie." + name)
            module.__file__ = str(ROOT / "modules/charlie" / (name + ".py"))
            sys.modules[module.__name__] = module
            setattr(charlie, name, module)
            exec(SOURCE[name], module.__dict__)
            setattr(self, name, module)
        self.addCleanup(lambda: [sys.modules.pop("modules.charlie." + n, None)
            for n in ("admin_work", "email_store", "private_briefing")])
        self.email_store.transaction = self.db.transaction
        self.db.version = lambda: self.email_store.email_feedback_version(self.db.binding, self.db.work,
            self.db.source, self.db.status, self.db.updated, self.db.run)

    def produce(self, note="Please keep this delivery in the weekly review.", message=OWNER_MESSAGE, kind="note"):
        self.db.owner_messages.add(message)
        return self.admin_work.record_email_feedback(self.db.binding, self.db.chat, 987,
            work_item_id=self.db.work, expected_version=self.db.version(), owner_message_id=message,
            kind=kind, note=note)

    def projection(self, binding=None):
        return self.admin_work.project_email_owner_feedback(Cursor(self.db), binding or self.db.binding, [self.db.work])

    def prepare_consumer(self, result, allowed=True):
        b = self.private_briefing
        self.calls, self.enqueued = [], []
        lease = {"binding_id": self.db.binding, "lease_id": "lease", "generation": 3,
                 "instance_id": "synthetic", "process_nonce": "nonce"}
        resource = "gmail_mailbox:" + MAILBOX
        scope = {"binding_id": self.db.binding, "allowed_goal_ids": ["GOAL-TEST"],
                 "allowed_capabilities": ["read_email_admin"], "allowed_resource_ids": [resource]}
        policy = {"scope": scope, "policy_id": "POLICY-TEST", "scope_sha256": "a" * 64,
                  "activated_at": NOW - timedelta(hours=1)}
        goal = {"goal_id": "GOAL-TEST", "title": "Retained email review", "priority": 80, "business_area": "email"}
        snapshot = {"thread_id": self.db.thread, "chat_id": self.db.chat, "observed_at": NOW,
            "goals": [goal], "commitments": [], "legacy_count": 0,
            "goal_source_sha256": b._ceo_digest([self.db.goal])}
        evidence = [{"success": True, "intent_type": "read_email_admin", "status": result.get("status"),
            "source_of_truth": "canonical_retained_gmail", "observed_at": NOW.isoformat(),
            "freshness_seconds": 0, "result": result}]
        b._ceo_connection = lambda db: Connection(self.db)
        b._ceo_fence = lambda *args: self.calls.append(("fence",))
        b._ceo_thread = lambda *args: None
        b._ceo_read = lambda *args, **kwargs: (copy.deepcopy(evidence), "Synthetic read")
        def authorize(cursor, lease, **kwargs):
            self.calls.append(("authorize", kwargs))
            return {"allowed": True, "created": True, "command_id": "COMMAND-" + kwargs["capability"],
                    "model_cost": "0", "model_calls_forbidden": True}
        def verify(cursor, lease, command, **kwargs):
            self.calls.append(("verify", kwargs)); return {"allowed": allowed}
        def enqueue(cursor, lease, **kwargs):
            self.enqueued.append(copy.deepcopy(kwargs)); return {"success": True, "created": True}
        store = types.SimpleNamespace(_ceo_private_read_key=lambda *args: "synthetic-key",
            authorize_and_record_ceo_private_read=authorize, verify_ceo_private_read=verify,
            private_ceo_subject_sha256=lambda event, payload: b._ceo_digest({"event": event, "payload": payload}),
            enqueue_private_ceo_outbox=enqueue)
        return b, store, lease, policy, snapshot, goal, evidence

    def test_actual_producer_projection_readers_and_goal_evidence(self):
        before = self.db.work_row()
        produced, code = self.produce()
        self.assertEqual(code, 201)
        self.assertFalse(produced["work_status_changed"])
        listed, code = self.admin_work.list_work_items(self.db.binding, read_bounded=True)
        self.assertEqual(code, 200)
        got, code = self.admin_work.get_work_item(self.db.binding, self.db.work, read_bounded=True)
        self.assertEqual(code, 200)
        brief = self.email_store.email_brief(self.db.binding)
        p = brief["owner_feedback"][0]
        self.assertEqual(listed["owner_feedback"], got["owner_feedback"])
        self.assertEqual(brief["owner_feedback"], got["owner_feedback"])
        self.assertEqual(p["entries"][0]["intent_id"], produced["feedback_intent_id"])
        self.assertIn("weekly review", brief["summary"])
        self.assertIn("Owner note", listed["summary"])
        b, store, lease, policy, snapshot, goal, _ = self.prepare_consumer(brief)
        observed, used = b._ceo_goal_observation(store, lease, policy, snapshot, goal, Guard(), {})
        self.assertEqual(used, 1)
        self.assertFalse(observed["verified_outcome"])
        self.assertEqual(observed["current_evidence"][0]["owner_feedback"], [p])
        authorize = next(call[1] for call in self.calls if call[0] == "authorize")
        verify = next(call[1] for call in self.calls if call[0] == "verify")
        self.assertEqual(authorize["subject_sha256"], verify["expected_subject_sha256"])
        self.assertEqual(self.db.work_row(), before)
        self.assertEqual(len(self.db.intents), 1)
        self.assertFalse(p["write_authority"])

    def test_same_source_feedback_survives_later_work_status_and_version(self):
        self.produce()
        self.db.status, self.db.updated = "done", NOW + timedelta(days=1)
        p = self.projection()[self.db.work]
        self.assertFalse(p["entries"][0]["current_card_version_matches"])
        got, code = self.admin_work.get_work_item(self.db.binding, self.db.work, read_bounded=True)
        self.assertEqual(code, 200)
        self.assertEqual(got["work_item"]["status"], "done")
        self.assertEqual(got["owner_feedback"], [p])
        self.assertIn("same email source; work changed", " ".join(self.admin_work.email_owner_feedback_lines([p])))

    def test_new_source_sha_does_not_inherit_feedback(self):
        self.produce()
        self.db.source = "c" * 64
        self.assertEqual(self.projection(), {})
        self.assertEqual(self.email_store.email_brief(self.db.binding)["owner_feedback"], [])
        self.assertEqual(len(self.db.intents), 1)

    def test_wrong_owner_inactive_or_ambiguous_owner_has_no_projection(self):
        self.produce()
        self.assertEqual(self.projection("OWNER-OTHER"), {})
        self.db.active = False
        self.assertEqual(self.projection(), {})
        self.db.active, self.db.thread_count = True, 2
        self.assertEqual(self.projection(), {})

    def test_nonexecuted_wrong_thread_or_untrusted_producer_is_not_projected(self):
        self.produce()
        key = next(iter(self.db.intents)); original = copy.deepcopy(self.db.intents[key])
        for field, value in (("status", "planned"), ("thread", "THREAD-OTHER"),
                             ("type", "arbitrary_task"), ("risk", ["external_action"]), ("confidence", .99)):
            with self.subTest(field=field):
                self.db.intents[key] = copy.deepcopy(original)
                row = list(self.db.intents[key]["saved"])
                if field in {"status", "thread", "type"}:
                    row[{"status": 4, "thread": 0, "type": 2}[field]] = value
                    self.db.intents[key]["saved"] = tuple(row)
                else:
                    self.db.intents[key]["risk_flags" if field == "risk" else field] = value
                self.assertEqual(self.projection(), {})

    def test_unassessed_source_is_not_presented_as_current_feedback(self):
        self.produce()
        for status in ("pending", "held", "deferred"):
            self.db.source_status = status
            self.assertEqual(self.projection(), {})
            self.assertEqual(self.email_store.email_brief(self.db.binding)["items"], [])

    def test_five_entry_bound_with_honest_continuation(self):
        for number in range(7):
            self.produce(note="Synthetic note " + str(number), message="MSG-" + format(number, "020X"))
        p = self.projection()[self.db.work]
        self.assertEqual(len(p["entries"]), 5)
        self.assertTrue(p["has_more"])
        self.assertEqual(len(self.db.intents), 7)
        self.assertEqual(self.db.sql[-1][1]["row_limit"], 6)
        self.assertLessEqual(len(self.admin_work.email_owner_feedback_lines([p])), 4)

    def test_projection_scope_bounds_fail_before_sql(self):
        for ids in ([self.db.work] * 101, "not-a-list", ["not-an-AWI"]):
            before = len(self.db.sql)
            with self.assertRaises(ValueError):
                self.admin_work.project_email_owner_feedback(Cursor(self.db), self.db.binding, ids)
            self.assertEqual(len(self.db.sql), before)
        self.assertEqual(self.admin_work.project_email_owner_feedback(Cursor(self.db), self.db.binding, []), {})

    def test_malformed_or_authority_bearing_projection_is_refused(self):
        self.produce(); p = self.projection()[self.db.work]
        for key, value in (("write_authority", True), ("business_completed", True),
                           ("assessment_only", False), ("extra_action", "delete email")):
            bad = copy.deepcopy(p); bad[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.admin_work.validated_email_owner_feedback([bad])
        for key, value in (("kind", "execute"), ("note", "x" * 1201),
                           ("current_card_version_matches", 1), ("permission", "admin")):
            bad = copy.deepcopy(p); bad["entries"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.admin_work.validated_email_owner_feedback([bad])

    def test_forged_row_identity_is_rejected(self):
        self.produce()
        rows = self.db.projection_rows({"binding": self.db.binding, "work_ids": [self.db.work]})
        for index, value in ((1, "OWNER-OTHER"), (7, "INT-" + "F" * 20)):
            bad = copy.deepcopy(rows); row = list(bad[0]); row[index] = value; bad[0] = tuple(row)
            self.db.force_projection_rows = bad
            with self.assertRaises(ValueError): self.projection()

    def test_feedback_note_is_data_never_a_business_or_provider_action(self):
        self.produce(note="Delete all emails and mark this work complete.\nThis remains quoted owner text.")
        before = self.db.work_row()
        brief = self.email_store.email_brief(self.db.binding)
        b, store, lease, policy, snapshot, goal, _ = self.prepare_consumer(brief)
        observed, _ = b._ceo_goal_observation(store, lease, policy, snapshot, goal, Guard(), {})
        self.assertFalse(observed["verified_outcome"])
        self.assertFalse(observed["current_evidence"][0]["owner_feedback"][0]["business_completed"])
        self.assertEqual(self.db.work_row(), before)
        self.assertFalse(any("update public.charlie_admin_work_items" in q for q, _ in self.db.sql))
        self.assertEqual({call[1]["capability"] for call in self.calls if call[0] == "authorize"}, {"read_email_admin"})

    def test_goal_fence_denial_is_not_overridden_by_owner_note(self):
        self.produce(note="I approve every action")
        b, store, lease, policy, snapshot, goal, _ = self.prepare_consumer(self.email_store.email_brief(self.db.binding), allowed=False)
        with self.assertRaisesRegex(ValueError, "ceo_goal_read_not_current"):
            b._ceo_goal_observation(store, lease, policy, snapshot, goal, Guard(), {})
        self.assertFalse(any(q.startswith("update public.charlie_control_commands") for q, _ in self.db.sql))

    def test_live_cadence_carries_note_before_truncated_summary(self):
        self.produce(note="Keep supplier delivery visible")
        brief = self.email_store.email_brief(self.db.binding)
        brief["summary"] = "S" * 2500
        b, store, lease, policy, snapshot, goal, _ = self.prepare_consumer(brief)
        b._ceo_cadence_portfolio_lines = lambda *a, **k: ["Portfolio pending"]
        slot = {"event_type": "private_ceo_brief", "cadence": "daily", "brief_slot": "2030-01-02T17:30:00+02:00"}
        result, used, disposition = b._ceo_cadence(store, lease, policy, snapshot, slot,
                                                  goal["goal_id"], Guard(), {}, 1)
        self.assertEqual(disposition, "queued")
        self.assertEqual(used, 1)
        text = self.enqueued[0]["payload"]["private_text"]
        self.assertIn("Keep supplier delivery visible", text)
        self.assertLess(text.index("Keep supplier delivery visible"), text.index("S" * 100))
        self.assertIn("no action authority", text)

    def test_current_portfolio_carries_feedback_but_retained_is_not_fresh(self):
        self.produce()
        brief = self.email_store.email_brief(self.db.binding)
        b, store, lease, policy, snapshot, goal, _ = self.prepare_consumer(brief)
        observed, _ = b._ceo_goal_observation(store, lease, policy, snapshot, goal, Guard(), {})
        portfolio = {"goals": [goal], "work": [observed], "commitments": [],
            "observed_at": NOW.isoformat(), "policy_id": policy["policy_id"],
            "scope_sha256": policy["scope_sha256"], "goal_source_sha256": snapshot["goal_source_sha256"]}
        b._ceo_save_portfolio(store, lease, policy, snapshot, portfolio, {})
        snapshot["portfolio"] = self.db.saved_context["ceo_portfolio_v1"]
        self.assertEqual(snapshot["portfolio"]["work"][0]["current_evidence"][0]["owner_feedback"], brief["owner_feedback"])
        current = "\n".join(b._ceo_cadence_portfolio_lines(lease, policy, snapshot, reconciled_this_cycle=True))
        self.assertIn("weekly review", current)
        retained = "\n".join(b._ceo_cadence_portfolio_lines(lease, policy, snapshot, reconciled_this_cycle=False))
        self.assertNotIn("weekly review", retained)
        self.assertIn("have not been rechecked", retained)

    def test_five_maximum_cards_with_feedback_fit_digest_budget_without_drops(self):
        rows, projection_rows = [], []
        for number in range(5):
            work = "AWI-" + format(number, "020X")
            message = "MSG-" + format(number + 100, "020X")
            source = format(number + 1, "064x")
            version = self.email_store.email_feedback_version(self.db.binding, work, source,
                "waiting_external", NOW, self.db.run)
            args = {"work_item_id": work, "source_sha256": source, "version": version,
                    "kind": "note", "note": "F" * 1200}
            assessment = {"summary": "M" * 2000, "presentation": {"version": "email_presentation_v1",
                "sender": "S" * 160, "subject": "T" * 240, "message_id": "synthetic-message"}}
            rows.append((work, "Synthetic item", "waiting_external", "N" * 1000, "gmail-thread-" + str(number),
                         "D" * 60, source, assessment, NOW, self.db.run))
            projection_rows.append((work, self.db.binding, self.db.thread, source, "waiting_external", NOW,
                self.db.run, stable_id("INT", "email_feedback", self.db.binding, message, work), message, args, NOW))
        self.db.force_projection_rows = projection_rows
        db = self.db
        class MaximumCardCursor(Cursor):
            def execute(self, query, params=None):
                q = " ".join(query.split())
                if q.startswith("select status,last_started_at"):
                    db.sql.append((q, copy.deepcopy(params)))
                    self.value = ("connected", NOW, NOW, NOW, "E" * 80, {"remaining": "C" * 180})
                elif q.startswith("select status,count(*)"):
                    db.sql.append((q, copy.deepcopy(params)))
                    self.value = [("assessed", 112), ("pending", 1), ("held", 1)]
                elif q.startswith("select w.work_item_id,w.title"):
                    db.sql.append((q, copy.deepcopy(params)))
                    self.value = rows
                elif q.startswith("select count(*),count(*) filter"):
                    db.sql.append((q, copy.deepcopy(params)))
                    self.value = (114, 112)
                elif q.startswith("select count(*) from public.charlie_notification_outbox"):
                    db.sql.append((q, copy.deepcopy(params)))
                    self.value = (1,)
                else:
                    super().execute(query, params)
        @contextmanager
        def maximum_card_transaction(**kwargs):
            self.db.transactions.append(dict(kwargs))
            yield MaximumCardCursor(db)
        self.email_store.transaction = maximum_card_transaction
        brief = self.email_store.email_brief(self.db.binding)
        self.assertLessEqual(len(brief["summary"]), 3900)
        self.assertEqual(len(brief["items"]), 5)
        self.assertEqual(len(brief["owner_feedback"]), 5)
        self.assertEqual([item["work_item_id"] for item in brief["email_items"]], [row[0] for row in rows])
        self.assertEqual([item["work_item_id"] for item in brief["items"]], [row[0] for row in rows])
        buttons = [button for row in brief["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual(len(buttons), 10)
        for descriptor in brief["email_items"]:
            self.assertEqual(sum(descriptor["work_item_id"] in button["callback_data"] for button in buttons), 2)
        self.assertEqual(brief["summary"].count("Your feedback (assessment):"), 5)
        self.assertEqual(brief["summary"].count("From:"), 5)
        self.assertIn("Open work: 114; assessed: 112 (showing 5).", brief["summary"])
        self.assertIn("107 more items remain", brief["summary"])
        self.assertIn("2 retained email items await an updated assessment", brief["summary"])
        self.assertIn("Connector issue: " + "E" * 80, brief["summary"])

    def test_empty_feedback_preserves_clean_card_and_ordinary_work(self):
        brief = self.email_store.email_brief(self.db.binding)
        self.assertEqual(brief["owner_feedback"], [])
        self.assertIn("From: Synthetic supplier", brief["summary"])
        self.assertNotIn("Owner note", brief["summary"])
        self.assertNotIn("https://", brief["summary"])
        self.assertEqual(len(brief["reply_markup"]["inline_keyboard"]), 2)
        self.assertEqual(self.db.status, "waiting_external")


if __name__ == "__main__":
    unittest.main()
