"""Focused commitment and typed due-read lifecycle regressions."""
import copy
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from modules.charlie import private_executive as executive
from modules.charlie import private_store as store
from modules.charlie import private_runtime as runtime
from modules.charlie import private_briefing as briefing


def denied(*args, **kwargs):
    raise AssertionError("external IO is forbidden in focused pure tests")

NOW = datetime(2026, 12, 20, 17, 0, tzinfo=timezone.utc)
BINDING = {"binding_id": "OWNER", "thread_id": "THREAD", "telegram_chat_id": "10"}

def scheduled(identifier="FOLLOWUP-A", kind="read_mission", args=None, subject=None):
    args = {"mission_id": "MISSION-A"} if args is None else args
    subject = {"type": "mission", "mission_id": "MISSION-A"} if subject is None else subject
    return {"follow_up_id": identifier, "request": "Check the original item", "binding_id": "OWNER",
            "source_message_id": "SOURCE-A", "due_at": (NOW - timedelta(minutes=1)).isoformat(),
            "status": "pending", "read_spec": {"intent_type": kind, "args": args, "subject": subject}}

class Database:
    def __init__(self, context=None):
        self.context = copy.deepcopy(context or {})
        self.outbox = {}
        self.binding = "OWNER"
        self.chat = "10"
        self.active = True
        self.open = 0
        self.locks = 0
        self.queries = []
        self.fail_commit_on_outbox = False
    def connect(self, *args, **kwargs):
        return Connection(self)

class Connection:
    def __init__(self, db):
        self.db = db
        self.locked = False
    def __enter__(self):
        self.db.open += 1
        self.state = copy.deepcopy((self.db.context, self.db.outbox))
        return self
    def __exit__(self, kind, value, trace):
        failed_commit = self.db.fail_commit_on_outbox and not kind and len(self.db.outbox) > len(self.state[1])
        if kind or failed_commit:
            self.db.context, self.db.outbox = self.state
        if self.locked:
            self.db.locks -= 1
        self.db.open -= 1
        if failed_commit:
            raise RuntimeError("synthetic commit failure")
    def cursor(self): return Cursor(self)

class Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.db = connection.db
        self.rows = []
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, query, values=None):
        values = values or {}
        query = " ".join(query.split()).lower()
        self.db.queries.append(query)
        if "for update" in query and not self.connection.locked:
            self.connection.locked = True
            self.db.locks += 1
        if query.startswith("select binding_id,open_context_json"):
            self.rows = [(self.db.binding, copy.deepcopy(self.db.context))]
        elif query.startswith("select t.thread_id,b.binding_id"):
            self.rows = [("THREAD", self.db.binding, self.db.chat, copy.deepcopy(self.db.context))] if self.db.active else []
        elif query.startswith("select b.binding_id,b.telegram_chat_id"):
            self.rows = [(self.db.binding, self.db.chat, copy.deepcopy(self.db.context))] if self.db.active else []
        elif query.startswith("insert into public.charlie_notification_outbox"):
            identifier = values["id"]
            if identifier in self.db.outbox:
                self.rows = []
            else:
                self.db.outbox[identifier] = json.loads(values["payload"])
                self.rows = [(identifier,)]
        elif query.startswith("select event_type,channel,recipient_key,idempotency_key,payload_json"):
            payload = self.db.outbox.get(values["id"])
            self.rows = [("private_executive_follow_up", "telegram", "owner", values["id"], copy.deepcopy(payload))] if payload else []
        elif query.startswith("update public.charlie_conversation_threads"):
            self.db.context = json.loads(values["context"])
            self.rows = [("THREAD",)] if "returning thread_id" in query else []
        else:
            raise AssertionError("Unexpected SQL in pure test: " + query)
    def fetchone(self):
        return self.rows.pop(0) if self.rows else None
    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

class RuntimeStore:
    def __init__(self, db):
        self.db = db
        self.messages = []
        self.intents = []
        self.tools = []
        self.qualifications = []
    def record_message(self, thread, role, content, **kwargs):
        message = {"message_id": "MSG-" + str(len(self.messages)), "role": role, "content": content}
        self.messages.append(message)
        return message, 201
    def recent_context(self, thread):
        return {"success": True, "messages": copy.deepcopy(self.messages), "open_context": copy.deepcopy(self.db.context)}, 200
    def record_intent(self, *args):
        self.intents.append(args)
        return {"intent_id": "INTENT-A"}, 201
    def record_tool_execution(self, *args, **kwargs):
        self.tools.append((args, kwargs))
        return {"success": True}, 201
    def qualify_private_scheduled_read(self, binding, descriptor, source_message_id, *, goal_id=None):
        self.qualifications.append((binding, copy.deepcopy(descriptor), source_message_id, goal_id))
        allowed = (binding == self.db.binding == "OWNER" and descriptor["binding_id"] == binding
            and descriptor["capability"] == "read_mission" and descriptor["resource_id"] == "core_mission:MISSION-A"
            and any(row["message_id"] == source_message_id and row["role"] == "owner" for row in self.messages))
        return {"allowed": allowed, "binding_id": binding, "goal_id": "GOAL-A", "policy_id": "POLICY-A", "scope_hash": "a"*64}, 200 if allowed else 403
    def update_thread_context(self, *args, **kwargs):
        with patch.object(store, "_connect", self.db.connect):
            return store.update_thread_context(*args, database_url="synthetic-only", **kwargs)

class FollowupLifecycleTests(unittest.TestCase):
    def sender(self, chat, text, **kwargs):
        return {"success": True, "status": "synthetic_sent"}, 200
    def handle(self, text, fixture, intents, tool=None, *, environ=None):
        def classify(value, context, **kwargs):
            return copy.deepcopy(intents[value])
        with patch.object(runtime, "plan_owner_intent", classify), patch.object(executive, "execute_private_tool", tool or (lambda *a, **k: ({"success": True, "summary": "Synthetic read"}, 200))):
            return runtime._handle_message({"update_id": "UPDATE-A", "message": {"text": text}}, BINDING, fixture, self.sender, {} if environ is None else environ)
    def due(self, db, tool=None):
        def read(kind, args, context=None):
            self.assertEqual(db.open, 0, "No DB transaction during source/model read")
            self.assertEqual(db.locks, 0, "No row lock during source/model read")
            return tool(kind, args, context) if tool else ({"success": True, "summary": "Fresh synthetic evidence"}, 200)
        with patch.object(briefing, "_connect", db.connect), patch.object(executive, "execute_private_tool", read), patch.object(briefing, "compose_executive_reply", lambda plan, evidence: "Synthetic read result"):
            return briefing.queue_due_private_followups(now=NOW, database_url="synthetic-only")
    def test_ordinary_read_retains_scheduled_entry_and_commitment(self):
        item = scheduled()
        commitment = {"type": "core_mission", "mission_id": "MISSION-A", "status": "monitoring"}
        db = Database({"scheduled_reads_v1": [item], "commitments": [commitment]})
        fixture = RuntimeStore(db)
        self.handle("What is CORE doing?", fixture, {"What is CORE doing?": {"type": "read_core_status", "confidence": .99, "args": {}, "risk_flags": []}})
        self.assertEqual(db.context["scheduled_reads_v1"], [item])
        self.assertEqual(db.context["commitments"], [commitment])
    def test_failed_ordinary_read_keeps_timed_entry_separate_from_diagnostic(self):
        item = scheduled()
        plan = executive.build_executive_plan("CORE status", {"type": "read_core_status", "args": {}}, {"open_context": {"scheduled_reads_v1": [item]}})
        context = executive.context_after_plan(plan, [{"success": False, "tool": "core_status", "status": 503, "result": {}}])
        self.assertEqual(context["scheduled_reads_v1"], [item])
        self.assertEqual(context["evidence_follow_ups"][0]["reason"], "authoritative_tool_failed")
    def test_failed_context_read_does_not_plan_or_overwrite(self):
        db = Database({"scheduled_reads_v1": [scheduled()]})
        fixture = RuntimeStore(db)
        fixture.recent_context = lambda thread: ({"success": False}, 503)
        with patch.object(runtime, "plan_owner_intent", denied):
            result, _ = runtime._handle_message({"update_id": "A", "message": {"text": "status"}}, BINDING, fixture, self.sender, {})
        self.assertEqual(result["action_status_code"], 503)
        self.assertEqual(db.context, {"scheduled_reads_v1": [scheduled()]})
        self.assertEqual(db.queries, [])
    def test_schedule_resolves_exact_read_and_owner_binding(self):
        db = Database()
        fixture = RuntimeStore(db)
        self.handle("Check A in 20 minutes", fixture, {
            "Check A in 20 minutes": {"type": "schedule_follow_up", "confidence": .99, "args": {"request": "Check A", "delay_minutes": 20}, "explicit_owner_command": True},
            "Check A": {"type": "read_mission", "confidence": .99, "args": {"mission_id": "MISSION-A"}},
        }, environ={"CHARLIE_CEO_WORKER_ENABLED": "1"})
        item = db.context["scheduled_reads_v1"][0]
        self.assertEqual(item["binding_id"], "OWNER")
        self.assertEqual(item["goal_id"], "GOAL-A")
        self.assertEqual(item["source_message_id"], "MSG-0")
        self.assertEqual(item["qualified_policy_id"], "POLICY-A")
        self.assertEqual(len(fixture.qualifications), 1)
        self.assertEqual(item["read_spec"], {"intent_type": "read_mission", "args": {"mission_id": "MISSION-A"}, "subject": {"type": "mission", "mission_id": "MISSION-A"}})
    def test_capacity_refusal_never_promises_or_drops_existing(self):
        items = [scheduled("FOLLOWUP-" + str(i)) for i in range(20)]
        db = Database({"scheduled_reads_v1": items})
        result, _ = self.handle("Check A in 20 minutes", RuntimeStore(db), {
            "Check A in 20 minutes": {"type": "schedule_follow_up", "confidence": .99, "args": {"request": "Check A", "delay_minutes": 20}, "explicit_owner_command": True},
            "Check A": {"type": "read_mission", "confidence": .99, "args": {"mission_id": "MISSION-A"}},
        }, environ={"CHARLIE_CEO_WORKER_ENABLED": "1"})
        self.assertNotIn("I will check", result["reply"])
        self.assertEqual(result["action_status_code"], 409)
        self.assertEqual(db.context["scheduled_reads_v1"], items)
    def test_exact_read_rejects_nonread_and_missing_targets(self):
        for intent in ({"type": "approve_mission", "args": {}}, {"type": "clarify", "args": {}}, {"type": "read_order", "args": {}}, {"type": "read_admin_work_item", "args": {}}, {"type": "read_core_status", "args": {}, "risk_flags": ["payment"]}):
            with self.subTest(intent=intent), self.assertRaises(ValueError):
                executive.build_executive_plan("Check later", intent, {}, exact_read=True)
    def test_append_and_stale_projection_preserve_database_followups(self):
        item = scheduled()
        concurrent = scheduled("FOLLOWUP-NEW")
        db = Database({"scheduled_reads_v1": [item, concurrent], "other": "current"})
        with patch.object(store, "_connect", db.connect):
            result, code = store.update_thread_context("THREAD", {"scheduled_reads_v1": [], "goal": "Read"})
        self.assertEqual(code, 200)
        self.assertEqual(db.context["scheduled_reads_v1"], [item, concurrent])
        self.assertEqual(db.context["other"], "current")
    def test_append_identity_and_binding_guards(self):
        db = Database({"scheduled_reads_v1": [scheduled()]})
        with patch.object(store, "_connect", db.connect):
            bad = scheduled("FOLLOWUP-B"); bad["binding_id"] = "OTHER"
            self.assertEqual(store.update_thread_context("THREAD", {}, append_scheduled_read=bad)[1], 403)
            changed = scheduled(); changed["due_at"] = NOW.isoformat()
            self.assertEqual(store.update_thread_context("THREAD", {}, append_scheduled_read=changed)[1], 409)
        self.assertEqual(db.context["scheduled_reads_v1"], [scheduled()])
    def test_exact_read_does_not_expand_capabilities(self):
        plan = executive.build_executive_plan("CORE and farm", {"type": "read_core_status", "args": {}}, {}, exact_read=True)
        with patch.object(executive, "execute_private_tool", return_value=({"success": True}, 200)) as tool, patch.object(executive, "follow_up_capabilities", side_effect=denied):
            evidence = executive.run_executive_plan(plan, "FOLLOWUP-A")
        self.assertEqual(tool.call_count, 1)
        self.assertEqual(len(evidence), 1)

    def test_identical_append_is_idempotent(self):
        item = scheduled()
        db = Database({"scheduled_reads_v1": [item]})
        with patch.object(store, "_connect", db.connect):
            result, code = store.update_thread_context("THREAD", {}, append_scheduled_read=item, database_url="synthetic-only")
        self.assertEqual(code, 200)
        self.assertEqual(db.context["scheduled_reads_v1"], [item])

    def test_unfenced_legacy_due_api_refuses_before_source_or_database(self):
        with patch.object(briefing, "_connect", side_effect=denied), patch.object(executive, "execute_private_tool", side_effect=denied):
            result, code = briefing.queue_due_private_followups()
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "private_followups_hosted_owner_required")
        self.assertEqual(result["queued"], [])

if __name__ == "__main__":
    # These are explicit hard stops, not evidence of live provider behaviour.
    import socket
    import subprocess
    import urllib.request
    socket.create_connection = denied
    socket.socket.connect = denied
    subprocess.Popen = denied
    urllib.request.urlopen = denied
    unittest.main(verbosity=2)
