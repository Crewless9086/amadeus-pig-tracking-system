"""Retirement preserves canonical history; uncertainty never frees capacity."""
import copy
import hashlib
import json
import unittest
from unittest.mock import Mock, patch

from modules.charlie import private_store as store
from modules.charlie import private_runtime as runtime
from modules.charlie import executive_store


ENTRY = {"follow_up_id": "FOLLOWUP-A", "binding_id": "OWNER-A", "status": "delivered",
         "outbox_id": "OUT-A", "command_id": "CMD-NOTIFY", "read_command_id": "CMD-READ",
         "read_spec": {"intent_type": "read_admin_work_items", "args": {}, "subject": {}},
         "request": "Read my retained work", "due_at": "2026-12-20T08:00:00+00:00"}
ENTRY.update(source_message_id="MSG-A", claimed_lease={"binding_id": "OWNER-A", "generation": 1})
PAYLOAD = {"version": "charlie_private_ceo_outbox_v1", "binding_id": "OWNER-A",
           "thread_id": "THREAD-A", "follow_up_id": "FOLLOWUP-A", "command_id": "CMD-NOTIFY",
           "chat_id": "101", "private_text": "Verified retained work", "cadence": "once",
           "delivery_receipt": {"telegram_message_id": 9,
           "telegram_chat_id": "101", "telegram_date": 1797753600}}


class Cursor:
    def __init__(self, payload=PAYLOAD, archive=True):
        self.payload = copy.deepcopy(payload)
        self.archive = archive
        self.calls = []
        subject = {"follow_up_id": ENTRY["follow_up_id"], "source_message_id": ENTRY["source_message_id"],
                   "read_spec": ENTRY["read_spec"], "due_at": ENTRY["due_at"], "goal_id": "GOAL-A"}
        self.command = {"version": "charlie_ceo_private_read_v1", "capability": "read_admin_work_items",
                        "resource_id": "charlie_owner:OWNER-A", "goal_id": "GOAL-A",
                        "lease": ENTRY["claimed_lease"], "model_cost": "0", "model_calls_forbidden": True,
                        "subject_sha256": digest(subject)}

    def execute(self, query, values):
        self.calls.append((query, values))

    def fetchone(self):
        query = self.calls[-1][0]
        if "select policy_id,payload_json,result_json" in query:
            return ("POL-A", self.command, {"read_succeeded": True})
        if "select message_id" in query:
            return ("MSG-A",)
        if "select policy_id,payload_json" in query:
            business = {k: v for k, v in self.payload.items() if k != "delivery_receipt"}
            return ("POL-A", {"version": "charlie_ceo_private_read_v1", "capability": "private_ceo_notify",
                    "resource_id": "telegram_private:101", "goal_id": "GOAL-A",
                    "subject_sha256": subject_digest("private_ceo_follow_up", business)})
        if query.lstrip().startswith("select"):
            return (self.payload,)
        return ("CMD-READ",) if self.archive else None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def subject_digest(event_type, payload):
    return digest({"event_type": event_type, "payload": {k: v for k, v in payload.items() if k != "command_id"}})


class FollowupRetirementTests(unittest.TestCase):
    def setUp(self):
        # Source-only join fixture until the independently authored outbox
        # helper is composed. Native qualification uses the real shared helper.
        self.subject_patch = patch.object(executive_store, "private_ceo_subject_sha256", subject_digest, create=True)
        self.subject_patch.start()
        self.addCleanup(self.subject_patch.stop)

    def test_exact_delivery_is_archived_in_full_before_projection_removal(self):
        cursor = Cursor()
        self.assertEqual(store._retire_delivered_reads(cursor, "OWNER-A", "THREAD-A", [ENTRY]), [])
        query, values = cursor.calls[-1]
        self.assertEqual(json.loads(values["lifecycle"]), ENTRY)
        self.assertIn("status='succeeded'", query)
        self.assertIn("scheduled_read_lifecycle", query)

    def test_failed_or_uncertain_or_unverified_delivery_is_never_retired(self):
        for state in ("pending", "claimed", "queued", "held", "delivery_uncertain"):
            entry = {**ENTRY, "status": state}
            cursor = Cursor()
            self.assertEqual(store._retire_delivered_reads(cursor, "OWNER-A", "THREAD-A", [entry]), [entry])
            self.assertEqual(cursor.calls, [])
        for bad in ({**PAYLOAD, "command_id": "OTHER"},
                    {**PAYLOAD, "delivery_receipt": {**PAYLOAD["delivery_receipt"], "telegram_chat_id": "OTHER"}}):
            cursor = Cursor(bad)
            self.assertEqual(store._retire_delivered_reads(cursor, "OWNER-A", "THREAD-A", [ENTRY]), [ENTRY])
            self.assertFalse(any(q.lstrip().startswith("update") for q, _ in cursor.calls))

    def test_wrong_same_owner_read_chain_never_frees_projection(self):
        cursor = Cursor()
        cursor.command["subject_sha256"] = "0" * 64
        self.assertEqual(store._retire_delivered_reads(cursor, "OWNER-A", "THREAD-A", [ENTRY]), [ENTRY])
        self.assertEqual(len(cursor.calls), 1)

    def test_missing_canonical_command_archive_keeps_projection(self):
        cursor = Cursor(archive=False)
        self.assertEqual(store._retire_delivered_reads(cursor, "OWNER-A", "THREAD-A", [ENTRY]), [ENTRY])

    def test_wake_only_after_committed_conversation_and_never_resends_on_unknown(self):
        binding = {"binding_id": "OWNER-A", "thread_id": "THREAD-A", "telegram_chat_id": "101"}
        fake = Mock()
        fake.record_message.return_value = ({"message_id": "MSG-A"}, 201)
        fake.request_private_ceo_wake.side_effect = RuntimeError("private exception must not escape")
        sender = Mock(return_value=({"status": "private_telegram_sent"}, 200))
        with self.assertLogs(runtime.__name__, level="ERROR"):
            result, code = runtime._reply(binding, "Retained", fake, sender, "1", [],
                                         {"CHARLIE_CEO_WORKER_ENABLED": "1"})
        self.assertEqual(code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(sender.call_count, 1)
        fake.request_private_ceo_wake.assert_called_once_with("OWNER-A")
        fake.reset_mock()
        fake.record_message.return_value = ({"success": False}, 503)
        runtime._reply(binding, "Retained", fake, sender, "2", [], {"CHARLIE_CEO_WORKER_ENABLED": "1"})
        fake.request_private_ceo_wake.assert_not_called()


if __name__ == "__main__":
    unittest.main()
