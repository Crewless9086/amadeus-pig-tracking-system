import unittest
import copy
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from unittest.mock import patch

from modules.charlie.private_runtime import handle_private_telegram_webhook
from scripts.charlie_mission_telegram import MissionControlResult


ENV = {
    "CHARLIE_PRIVATE_EXECUTIVE_ENABLED": "1",
    "CHARLIE_PRIVATE_TELEGRAM_BOT_TOKEN": "test-token",
    "CHARLIE_PRIVATE_TELEGRAM_WEBHOOK_SECRET": "s" * 32,
    "CHARLIE_PRIVATE_TELEGRAM_OWNER_USER_ID": "10",
    "CHARLIE_PRIVATE_TELEGRAM_OWNER_CHAT_ID": "10",
}
HEADERS = {"X-Telegram-Bot-Api-Secret-Token": "s" * 32}


class FakeStore:
    def __init__(self):
        self.claimed = set()
        self.messages = []
        self.intents = []
        self.tools = []
        self.bundles = {}
        self.context = {}
        self.completions = []
        self.claim_lock = Lock()
        self.qualifications = []

    def claim_update(self, update, callback=""):
        with self.claim_lock:
            created = update not in self.claimed
            self.claimed.add(update)
        return {"success": True, "created": created, "update_key": "UPDATE-" + update}, 201 if created else 200

    def complete_update(self, *args, **kwargs):
        self.completions.append((args, kwargs))
        return {"success": True}, 200
    def bind_owner(self, user, chat, metadata=None): return {"success": True, "binding_id": "OWNER", "thread_id": "THREAD", "telegram_chat_id": chat}, 200
    def record_message(self, thread, role, content, **kwargs):
        row = {"message_id": f"MSG-{len(self.messages)}", "role": role, "content": content}
        self.messages.append(row)
        return row, 201
    def recent_context(self, thread): return {"messages": self.messages, "open_context": copy.deepcopy(self.context)}, 200
    def record_intent(self, thread, message, intent):
        self.intents.append(intent)
        return {"intent_id": "INTENT-1"}, 201
    def record_tool_execution(self, *args, **kwargs): self.tools.append((args, kwargs)); return {"success": True}, 201
    def create_approval_bundle(self, thread, title, summary, decisions, recommendation, state_hash):
        self.bundles["BUNDLE-1"] = decisions
        return {"bundle_id": "BUNDLE-1"}, 201
    def decide_bundle(self, bundle, decision): return {"success": True, "status": decision, "bundle_id": bundle}, 200
    def remember_preference(self, key, value, message, approved=False): return {"success": True, "status": "approved"}, 200
    def qualify_private_scheduled_read(self, binding, descriptor, source_message_id, *, goal_id=None):
        # Explicit current-owner qualification fixture, not a production grant.
        self.qualifications.append((binding, copy.deepcopy(descriptor), source_message_id, goal_id))
        allowed = (binding == "OWNER" and descriptor["binding_id"] == binding
            and descriptor["capability"] == "read_core_status"
            and descriptor["resource_id"] == "core_repository:Crewless9086/amadeus-pig-tracking-system"
            and any(row["message_id"] == source_message_id and row["role"] == "owner" for row in self.messages))
        return {"allowed": allowed, "binding_id": binding, "goal_id": "GOAL-A", "policy_id": "POLICY-A", "scope_hash": "a"*64}, 200 if allowed else 403

    def update_thread_context(self, thread, context, summary="", append_scheduled_read=None):
        scheduled = copy.deepcopy(self.context.get("scheduled_reads_v1") or [])
        if append_scheduled_read is not None:
            scheduled.append(copy.deepcopy(append_scheduled_read))
        self.context.update(context)
        self.context["scheduled_reads_v1"] = scheduled
        return {"success": True, "status": "context_updated"}, 200


def payload(update_id, text="status"):
    return {"update_id": update_id, "message": {"message_id": 4, "from": {"id": 10}, "chat": {"id": 10, "type": "private"}, "text": text}}


class CharliePrivateRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.sent = []
        self.sender = lambda chat, text, **kwargs: (self.sent.append((chat, text, kwargs)) or {"success": True, "status": "sent"}, 200)

    @patch("modules.charlie.private_executive.execute_private_tool", return_value=({"summary": "CORE is healthy."}, 200))
    def test_duplicate_update_sends_exactly_once(self, _tool):
        first, code = handle_private_telegram_webhook(payload("1"), HEADERS, environ=ENV, sender=self.sender, store=self.store)
        duplicate, duplicate_code = handle_private_telegram_webhook(payload("1"), HEADERS, environ=ENV, sender=self.sender, store=self.store)
        self.assertEqual((code, duplicate_code), (200, 200))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(duplicate["status"], "duplicate_update_ignored")

    @patch("modules.charlie.private_executive.execute_private_tool")
    def test_concurrent_replay_acknowledges_exactly_once_with_zero_unrelated_effects(self, tool):
        mission_id = "CMQ-20260813-02A"
        tool.return_value = ({"success": True, "status": "mission_ready", "summary": "Mission ready.", "mission": {"mission_id": mission_id}}, 200)
        acceptance = payload("opaque-concurrent", f"Status of mission {mission_id}")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _index: handle_private_telegram_webhook(acceptance, HEADERS, environ=ENV, sender=self.sender, store=self.store), range(2)))
        self.assertEqual(sorted(result[0]["status"] for result in results), ["duplicate_update_ignored", "private_charlie_replied"])
        tool.assert_called_once()
        self.assertEqual(tool.call_args.args[:2], ("read_mission", {"mission_id": mission_id}))
        context = tool.call_args.args[2]
        self.assertEqual(context["binding_id"], "OWNER")
        self.assertEqual(context["source_message_id"], "MSG-0")
        self.assertEqual(context["intent_id"], "INTENT-1")
        self.assertEqual(context["subject"], {"type": "mission", "mission_id": mission_id})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.store.intents), 1)

    @patch("modules.charlie.private_runtime.execute_private_tool")
    def test_create_mission_is_acknowledged_once_and_replay_creates_no_second_effect(self, tool):
        tool.return_value = ({"success": True, "status": "mission_created_verified", "summary": "Mission created and verified.", "mission_id": "CHARLIE-MISSION-OPAQUE-02A"}, 200)
        acceptance = payload("opaque-create", "Create a mission CMQ-20260813-02A durable queue acknowledgement only")
        first = handle_private_telegram_webhook(acceptance, HEADERS, environ=ENV, sender=self.sender, store=self.store)
        replay = handle_private_telegram_webhook(acceptance, HEADERS, environ=ENV, sender=self.sender, store=self.store)
        self.assertEqual(first[1], 200)
        self.assertEqual(replay[0]["status"], "duplicate_update_ignored")
        tool.assert_called_once()
        self.assertEqual(tool.call_args.args[0], "create_mission")
        self.assertEqual(tool.call_args.args[1]["title"], "CMQ-20260813-02A durable queue acknowledgement only")
        self.assertEqual(len(self.sent), 1)

    def test_unauthorized_update_sends_nothing(self):
        bad = payload("2")
        bad["message"]["from"]["id"] = 99
        result, code = handle_private_telegram_webhook(bad, HEADERS, environ=ENV, sender=self.sender, store=self.store)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "unauthorized_update_ignored")
        self.assertEqual(self.sent, [])

    def test_ambiguous_text_asks_clarification_without_tool(self):
        result, code = handle_private_telegram_webhook(payload("3", "please sort it"), HEADERS, environ=ENV, sender=self.sender, store=self.store)
        self.assertEqual(code, 200)
        self.assertIn("right thing", result["reply"])
        self.assertEqual(self.store.tools, [])

    def test_explicit_preference_is_remembered(self):
        result, code = handle_private_telegram_webhook(payload("5", "Remember that I only want urgent CORE alerts"), HEADERS, environ=ENV, sender=self.sender, store=self.store)
        self.assertEqual(code, 200)
        self.assertIn("saved", result["reply"])

    def test_red_zone_request_creates_bundle_without_execution(self):
        result, code = handle_private_telegram_webhook(payload("6", "Send the quote to the customer"), HEADERS, environ=ENV, sender=self.sender, store=self.store)
        self.assertEqual(code, 200)
        self.assertIn("owner decision", result["reply"])
        self.assertEqual(len(self.store.bundles), 1)
        self.assertEqual(self.store.tools, [])

    def test_callback_acknowledged_once_and_duplicate_skipped(self):
        ack = []
        callback = {"update_id": "4", "callback_query": {"id": "CB-1", "from": {"id": 10}, "message": {"chat": {"id": 10, "type": "private"}}, "data": "cp:BUNDLE-1:approve"}}
        answer = lambda callback_id, **kwargs: ack.append(callback_id)
        self.assertEqual(handle_private_telegram_webhook(callback, HEADERS, environ=ENV, sender=self.sender, callback_answerer=answer, store=self.store)[1], 200)
        self.assertEqual(handle_private_telegram_webhook(callback, HEADERS, environ=ENV, sender=self.sender, callback_answerer=answer, store=self.store)[1], 200)
        self.assertEqual(ack, ["CB-1"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("approved and recorded", self.sent[0][1])

    @patch("scripts.charlie_mission_telegram.handle_callback")
    def test_core_decision_callback_runs_through_private_charlie_and_persists_outcome(self, handle):
        handle.return_value = (
            MissionControlResult(True, "approvefinal", mission_id="MISSION-12345678"),
            {"mission_id": "MISSION-12345678", "status": "release_approved"},
        )
        ack = []
        callback = {
            "update_id": "CM-1",
            "callback_query": {
                "id": "CB-CM-1", "from": {"id": 10},
                "message": {"chat": {"id": 10, "type": "private"}},
                "data": "cm:approvefinal:token:revision",
            },
        }
        result, code = handle_private_telegram_webhook(
            callback, HEADERS, environ=ENV, sender=self.sender,
            callback_answerer=lambda callback_id, **_kwargs: ack.append(callback_id), store=self.store,
        )
        self.assertEqual(code, 200)
        self.assertEqual(ack, ["CB-CM-1"])
        self.assertEqual(result["callback"]["mission_status"], "release_approved")
        self.assertEqual(self.store.completions[-1][1]["result"]["callback"]["mission_id"], "MISSION-12345678")
        self.assertIn("CHARLIE recorded", self.sent[-1][1])

    @patch("scripts.charlie_mission_telegram.handle_callback")
    def test_core_decision_completion_failure_is_fail_closed_without_replay(self, handle):
        handle.return_value = (
            MissionControlResult(True, "approvefinal", mission_id="MISSION-12345678"),
            {"mission_id": "MISSION-12345678", "status": "release_approved"},
        )
        self.store.complete_update = lambda *_args, **_kwargs: ({"success": False, "status": "db_failed"}, 503)
        callback = {
            "update_id": "CM-FAIL",
            "callback_query": {
                "id": "CB-CM-FAIL", "from": {"id": 10},
                "message": {"chat": {"id": 10, "type": "private"}},
                "data": "cm:approvefinal:token:revision",
            },
        }
        result, code = handle_private_telegram_webhook(
            callback, HEADERS, environ=ENV, sender=self.sender,
            callback_answerer=lambda *_args, **_kwargs: None, store=self.store,
        )
        self.assertEqual(code, 503)
        self.assertEqual(result["status"], "private_update_completion_failed")
        self.assertFalse(result["owner_action_replayed"])
        handle.assert_called_once()

    @patch("modules.charlie.private_executive.execute_private_tool")
    def test_core_question_runs_evidence_plan_and_persists_goal(self, execute):
        execute.side_effect = lambda intent_type, _args, context=None: {
            "read_core_status": ({"success": True, "summary": "CORE has one active mission.", "active_missions": [{"mission_id": "M-12345678", "title": "Runtime v2"}]}, 200),
            "read_blocked": ({"success": True, "missions": []}, 200),
            "read_decisions": ({"success": True, "items": []}, 200),
        }[intent_type]
        result, code = handle_private_telegram_webhook(payload("7", "What is happening with CORE?"), HEADERS, environ=ENV, sender=self.sender, store=self.store)
        self.assertEqual(code, 200)
        self.assertIn("one active mission", result["reply"])
        self.assertEqual(execute.call_count, 2)
        for call in execute.call_args_list:
            self.assertEqual(call.args[2]["binding_id"], "OWNER")
            self.assertEqual(call.args[2]["source_message_id"], "MSG-0")
        self.assertEqual(self.store.context["active_subject"]["mission_id"], "M-12345678")

    def test_follow_up_is_persisted_without_business_action(self):
        disabled = FakeStore()
        refused, _ = handle_private_telegram_webhook(payload("8-off", "Check CORE status in 20 minutes"), HEADERS, environ=ENV, sender=self.sender, store=disabled)
        self.assertNotIn("I will check", refused["reply"])
        self.assertEqual(disabled.qualifications, [])
        self.assertNotIn("scheduled_reads_v1", disabled.context)
        result, code = handle_private_telegram_webhook(payload("8", "Check CORE status in 20 minutes"), HEADERS,
            environ={**ENV, "CHARLIE_CEO_WORKER_ENABLED": "1"}, sender=self.sender, store=self.store)
        self.assertEqual(code, 200)
        self.assertIn("20 minute", result["reply"])
        self.assertEqual(self.store.context["stage"], "monitoring")
        self.assertEqual(self.store.context["scheduled_reads_v1"][0]["status"], "pending")
        self.assertEqual(self.store.context["scheduled_reads_v1"][0]["read_spec"]["intent_type"], "read_core_status")
        self.assertEqual(self.store.context["scheduled_reads_v1"][0]["binding_id"], "OWNER")
        scheduled = self.store.context["scheduled_reads_v1"][0]
        self.assertEqual(scheduled["goal_id"], "GOAL-A")
        self.assertEqual(scheduled["source_message_id"], "MSG-0")
        self.assertEqual(scheduled["qualified_policy_id"], "POLICY-A")
        self.assertEqual(len(self.store.qualifications), 1)


if __name__ == "__main__":
    unittest.main()
