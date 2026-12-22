"""Synthetic SQL/transaction contract tests; no product imports or PostgreSQL."""
import ast
import copy
import hashlib
import json
import re
import sys
import types
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NS = {"hashlib": hashlib, "json": json, "re": re, "datetime": datetime,
      "WORK_ID": re.compile(r"AWI-[A-F0-9]{20}\Z")}


def _load_actual_defs(relative, names):
    tree = ast.parse((ROOT / relative).read_bytes())
    selected = [node for node in tree.body
                if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names]
    if {node.name for node in selected} != names:
        raise AssertionError("Exact owning source definitions required: " + relative)
    exec(compile(ast.Module(body=selected, type_ignores=[]), relative, "exec"), NS)


_load_actual_defs("modules/charlie/private_store.py", {"stable_id"})
_load_actual_defs("modules/charlie/email_store.py", {"email_feedback_version", "email_feedback_items"})
_load_actual_defs("modules/charlie/admin_work.py", {
    "_EmailFeedbackRefusal", "_email_feedback_identity", "_email_feedback_cursor",
    "resolve_email_feedback", "record_email_feedback", "project_email_owner_feedback",
    "validated_email_owner_feedback"})


class Database:
    def __init__(self):
        self.binding, self.chat, self.thread = "OWNER-TEST", "12345", "THREAD-TEST"
        self.work, self.source, self.message = "AWI-" + "A" * 20, "b" * 64, "MSG-" + "C" * 20
        self.updated = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        self.row = [self.work, "waiting_owner", self.updated, "ARUN-TEST", "Review this", None,
                    self.source, {"summary": "Safe assessment", "next_action": "Read retained result",
                    "presentation": {"version": "email_presentation_v1", "sender": "Supplier",
                                     "subject": "Invoice", "message_id": "m1"},
                    "raw_body": "MUST NOT BE RETURNED"}, "Original title"]
        self.refresh()
        self.owner = (self.binding, self.thread, self.chat)
        self.owner_message = (self.message,)
        self.intents, self.sql, self.transactions = {}, [], []
        self.ack_unknown = False
        self.fail_sql = False
        self.ordinary_reply_without_email_items = False

    def refresh(self):
        self.version = NS["email_feedback_version"](self.binding, self.work, self.row[6],
                                                  self.row[1], self.row[2], self.row[3])
        self.descriptor = {"work_item_id": self.work, "source_sha256": self.source, "version": self.version}
        self.receipt = {"telegram_message_id": 987, "telegram_chat_id": self.chat, "telegram_date": 1797933600}
        self.origins = [([dict(self.descriptor)], dict(self.receipt))]

    @contextmanager
    def transaction(self, **kwargs):
        self.transactions.append(kwargs)
        pending = copy.deepcopy(self.intents)
        cursor = Cursor(self, pending)
        yield cursor
        self.intents = pending
        if self.ack_unknown:
            raise ConnectionError("synthetic commit acknowledgement uncertainty")


class Cursor:
    def __init__(self, db, pending):
        self.db, self.pending, self.one, self.many = db, pending, None, []

    def execute(self, query, params):
        self.db.sql.append((query, copy.deepcopy(params)))
        if self.db.fail_sql:
            raise RuntimeError("synthetic SQL refusal")
        if query.startswith("with current_owner as"):
            self.many = []  # Projection itself is exercised by the owning integration suite.
        elif query.startswith("select b.binding_id"):
            self.one = self.db.owner
        elif "union all" in query:
            if self.db.ordinary_reply_without_email_items:
                assert "payload_json ? 'email_items'" in query
                assert "metadata_json ? 'email_items'" in query
                self.many = []
            else:
                if any(origin[0] == [] for origin in self.db.origins):
                    assert "payload_json->'email_items' <> '[]'::jsonb" in query
                    assert "metadata_json->'email_items' <> '[]'::jsonb" in query
                self.many = copy.deepcopy([origin for origin in self.db.origins if origin[0] != []])
        elif query.startswith("select w.work_item_id"):
            self.one = copy.deepcopy(tuple(self.db.row)) if self.db.row else None
        elif query.startswith("select s.source_sha256"):
            self.one = (self.db.row[6],) if self.db.row else None
        elif query.startswith("select message_id"):
            self.one = self.db.owner_message
        elif query.startswith("insert into"):
            self.assert_feedback_insert(query)
            value = (params["thread"], params["message"], "email_owner_feedback_v1",
                     json.loads(params["args"]), "executed")
            if params["id"] in self.pending:
                self.one = None
            else:
                self.pending[params["id"]] = value
                self.one = (params["id"],)
        elif query.startswith("select thread_id"):
            self.one = self.pending.get(params["id"])
        else:
            raise AssertionError("Unexpected SQL")

    @staticmethod
    def assert_feedback_insert(query):
        assert "public.charlie_owner_intents" in query
        assert "on conflict(intent_id) do nothing" in query

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.many


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        module = types.ModuleType("modules.charlie.email_store")
        module.transaction = self.db.transaction
        module.email_feedback_items = NS["email_feedback_items"]
        module.email_feedback_version = NS["email_feedback_version"]
        self.old = {name: sys.modules.get(name) for name in
                    ("modules", "modules.charlie", "modules.charlie.email_store")}
        sys.modules["modules"] = types.ModuleType("modules")
        sys.modules["modules.charlie"] = types.ModuleType("modules.charlie")
        sys.modules["modules.charlie.email_store"] = module

    def tearDown(self):
        for name, value in self.old.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

    def resolve(self, **extra):
        return NS["resolve_email_feedback"](self.db.binding, self.db.chat, 987, **extra)

    def record(self, **extra):
        args = {"work_item_id": self.db.work, "expected_version": self.db.version,
                "owner_message_id": self.db.message, "kind": "useful"}
        args.update(extra)
        return NS["record_email_feedback"](self.db.binding, self.db.chat, 987, **args)

    def test_bad_public_identity_refuses_before_transaction(self):
        for binding, chat, message in [(None, "123", 1), ("OWNER", "other", 1),
                                      ("OWNER", "123", True), ("OWNER", "123", 0)]:
            self.assertEqual(NS["resolve_email_feedback"](binding, chat, message)[1], 400)
        self.assertEqual(self.resolve(work_item_id=self.db.work)[1], 400)
        self.assertEqual(self.resolve(work_item_id=self.db.work, expected_version="bad")[1], 400)
        self.assertEqual(self.record(kind=[])[1], 400)
        self.assertFalse(self.db.transactions)

    def test_actual_safe_projection_and_readonly_repeatable_context(self):
        result, code = self.resolve()
        self.assertEqual(code, 200)
        self.assertEqual(result["email_items"], [self.db.descriptor])
        self.assertEqual(result["item"]["subject"], "Invoice")
        self.assertEqual(result["item"]["summary"], "Safe assessment")
        self.assertNotIn("MUST NOT BE RETURNED", json.dumps(result))
        self.assertTrue(self.db.transactions[0]["read_only"])
        self.assertTrue(self.db.transactions[0]["repeatable_read"])
        sql = "\n".join(q for q, _ in self.db.sql)
        for predicate in ("s.binding_id=w.binding_id", "s.work_item_id=w.work_item_id", "s.status='assessed'",
                          "m.role='tool'", "b.status='active'", "t.status='active'"):
            self.assertIn(predicate, sql)

    def test_conversation_and_outbox_same_delivery_are_deduplicated(self):
        self.db.origins.append(copy.deepcopy(self.db.origins[0]))
        self.db.origins[1][1]["telegram_chat_id"] = int(self.db.chat)
        self.assertEqual(self.resolve()[1], 200)
        sql = self.db.sql[1][0]
        self.assertIn("role='charlie'", sql)
        self.assertIn("status='sent'", sql)
        self.assertIn("channel='telegram'", sql)
        self.assertIn("recipient_key='owner'", sql)
        self.assertIn("('private_email_admin','private_email_brief')", sql)

    def test_wrong_owner_or_chat_does_not_resolve(self):
        self.db.owner = ("OWNER-OTHER", self.db.thread, self.db.chat)
        self.assertEqual(self.resolve()[1], 403)
        self.db.owner = (self.db.binding, self.db.thread, "999")
        self.assertEqual(self.resolve()[1], 403)

    def test_unknown_origin_is_the_only_planner_fallback(self):
        self.db.origins = []
        result, code = self.resolve()
        self.assertEqual((code, result["status"]), (404, "email_feedback_not_target"))

    def test_missing_and_malformed_receipts_hold(self):
        for receipt in [None, {}, {**self.db.receipt, "telegram_date": 0},
                        {**self.db.receipt, "telegram_date": True},
                        {**self.db.receipt, "telegram_message_id": "987"},
                        {**self.db.receipt, "telegram_chat_id": True},
                        {**self.db.receipt, "telegram_chat_id": "other"}]:
            with self.subTest(receipt=receipt):
                self.db.origins = [([self.db.descriptor], receipt)]
                self.assertEqual(self.resolve()[1], 409)

    def test_actual_integer_telegram_chat_receipt_is_supported(self):
        self.db.origins[0][1]["telegram_chat_id"] = int(self.db.chat)
        self.assertEqual(self.resolve()[1], 200)

    def test_ordinary_reply_without_email_metadata_falls_back(self):
        self.db.ordinary_reply_without_email_items = True
        self.db.origins = [(None, self.db.receipt)]
        result, code = self.resolve()
        self.assertEqual((code, result["status"]), (404, "email_feedback_not_target"))

    def test_reconnect_or_empty_digest_descriptor_preserves_normal_reply_fallback(self):
        for copies in (1, 2):
            self.db.origins = [([], dict(self.db.receipt)) for _ in range(copies)]
            result, code = self.resolve()
            self.assertEqual((code, result["status"]), (404, "email_feedback_not_target"))
        self.assertFalse(any(query.startswith("select w.work_item_id") for query, _ in self.db.sql))
        self.assertEqual(self.db.intents, {})

    def test_note_bound_refuses_before_transaction(self):
        self.assertEqual(self.record(kind="note", note="x" * 1201)[1], 400)
        self.assertFalse(self.db.transactions)

    def test_malformed_descriptors_hold(self):
        for descriptor in [{**self.db.descriptor, "body": "bad"},
                           {**self.db.descriptor, "source_sha256": "bad"},
                           {**self.db.descriptor, "version": "bad"}]:
            self.db.origins = [([descriptor], self.db.receipt)]
            self.assertEqual(self.resolve()[1], 409)

    def test_stale_source_or_work_version_refuses(self):
        self.db.row[6] = "d" * 64
        self.assertEqual(self.resolve()[1], 409)
        self.db.row[6] = self.db.source
        self.db.row[3] = "NEW-RUN"
        self.assertEqual(self.resolve()[1], 409)
        self.db.row[3] = "ARUN-TEST"
        self.assertEqual(self.resolve(work_item_id=self.db.work, expected_version="0" * 12)[1], 409)

    def test_multiple_targets_require_selection(self):
        other = {**self.db.descriptor, "work_item_id": "AWI-" + "D" * 20}
        self.db.origins = [([self.db.descriptor, other], self.db.receipt)]
        result, code = self.resolve()
        self.assertEqual(code, 409)
        self.assertEqual(result["status"], "email_feedback_ambiguous")
        self.assertEqual(len(result["email_items"]), 2)
        self.assertEqual(self.resolve(work_item_id=self.db.work, expected_version=self.db.version)[1], 200)

    def test_inconsistent_origins_hold(self):
        self.db.origins.append(([{**self.db.descriptor, "source_sha256": "e" * 64}], self.db.receipt))
        self.assertEqual(self.resolve()[1], 409)

    def test_note_and_useful_keep_immutable_owner_history_only(self):
        result, code = self.record(kind="note", note="Owner's exact free-text note")
        self.assertEqual(code, 201)
        self.assertFalse(result["work_status_changed"])
        self.assertFalse(result["business_completed"])
        self.assertFalse(result["email_action_performed"])
        saved = next(iter(self.db.intents.values()))
        self.assertEqual(saved[3], {"work_item_id": self.db.work, "source_sha256": self.db.source,
                                  "version": self.db.version, "kind": "note", "note": "Owner's exact free-text note"})
        self.assertFalse(self.db.transactions[0]["read_only"])
        self.assertTrue(self.db.transactions[0]["repeatable_read"])
        self.assertTrue(all(not q.lstrip().lower().startswith(("update", "delete")) for q, _ in self.db.sql))
        self.assertIn("for update of b,t", self.db.sql[0][0])
        self.assertIn("for update of s", self.db.sql[2][0])
        self.assertIn("for update of w", self.db.sql[3][0])
        self.assertNotIn("for update of w,s", self.db.sql[3][0])

    def test_stale_source_holds_before_acquiring_work_lock(self):
        self.db.row[6] = "e" * 64
        self.assertEqual(self.record()[1], 409)
        self.assertIn("for update of s", self.db.sql[-1][0])
        self.assertFalse(any(q.startswith("select w.work_item_id") for q, _ in self.db.sql))
        self.assertFalse(self.db.intents)

    def test_same_message_is_idempotent_and_changed_assertion_conflicts(self):
        first, _ = self.record(kind="irrelevant")
        second, code = self.record(kind="irrelevant")
        self.assertEqual(code, 200)
        self.assertFalse(second["created"])
        self.assertEqual(first["feedback_intent_id"], second["feedback_intent_id"])
        self.assertEqual(self.record(kind="useful")[1], 409)
        self.assertEqual(len(self.db.intents), 1)

    def test_each_genuine_owner_message_remains_in_history(self):
        self.record()
        self.db.message = "MSG-" + "D" * 20
        self.db.owner_message = (self.db.message,)
        self.record(kind="note", note="second assertion")
        self.assertEqual(len(self.db.intents), 2)

    def test_wrong_owner_message_cannot_write(self):
        self.db.owner_message = None
        self.assertEqual(self.record()[1], 403)
        self.assertFalse(self.db.intents)

    def test_terminal_item_does_not_accept_new_feedback(self):
        for status in ("done", "cancelled"):
            self.db.row[1] = status
            self.db.refresh()
            self.assertEqual(self.record()[1], 409)
        self.assertFalse(self.db.intents)

    def test_unknown_commit_is_not_reported_recorded_or_retried(self):
        self.db.ack_unknown = True
        result, code = self.record()
        self.assertEqual(code, 503)
        self.assertTrue(result["reconciliation_required"])
        self.assertFalse(result["retry_permitted"])
        self.assertEqual(len(self.db.transactions), 1)
        self.assertEqual(len(self.db.intents), 1)

    def test_missing_presentation_is_not_invented_from_title(self):
        self.db.row[7].pop("presentation")
        item = self.resolve()[0]["item"]
        self.assertEqual(item["sender"], "Sender not retained")
        self.assertEqual(item["subject"], "Subject not retained")
        self.db.row[7]["presentation"] = {"version": "email_presentation_v1", "sender": "", "subject": ""}
        item = self.resolve()[0]["item"]
        self.assertEqual(item["sender"], "Sender not provided")
        self.assertEqual(item["subject"], "Subject not provided")


if __name__ == "__main__":
    unittest.main(verbosity=2)
