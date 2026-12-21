"""Email feedback joins: actual runtime source with synthetic local dependencies.

No Telegram, model, mailbox or database call is made by these tests.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
WORK = "AWI-" + "A" * 20
VERSION = "B" * 12
DESCRIPTOR = {"work_item_id": WORK, "source_sha256": "c" * 64, "version": VERSION}
ITEM = {"work_item_id": WORK, "sender": "Maya <maya@example.test>",
        "subject": "Delivery date confirmation", "summary": "The supplier asks you to confirm Friday.",
        "next_action": "Confirm whether Friday works.", "status": "waiting_owner"}
ENV = {"CHARLIE_EXECUTIVE_ENABLED": "1", "CHARLIE_TELEGRAM_BOT_TOKEN": "synthetic-token",
       "CHARLIE_TELEGRAM_WEBHOOK_SECRET": "s" * 40,
       "CHARLIE_TELEGRAM_OWNER_USER_ID": "7", "CHARLIE_TELEGRAM_OWNER_CHAT_ID": "7"}
HEADERS = {"X-Telegram-Bot-Api-Secret-Token": "s" * 40}


def module(name, **values):
    value = types.ModuleType(name)
    value.__dict__.update(values)
    return value


def forbidden(*args, **kwargs):
    raise AssertionError("Unexpected dependency/provider use")


def load_source(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


def descriptors(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 5:
        raise ValueError("bad descriptors")
    for value in values:
        if set(value) != {"work_item_id", "source_sha256", "version"}:
            raise ValueError("bad descriptor keys")
    return [dict(value) for value in values]


def keyboard(values):
    return {"inline_keyboard": [[{"text": "Details", "callback_data":
        "ef:" + value["work_item_id"] + ":" + value["version"] + ":details"}]
        for value in descriptors(values)]}


class Store:
    def __init__(self):
        self.claimed = set()
        self.messages = []
        self.intents = []
        self.completions = []

    def claim_update(self, update_id, callback_id):
        created = update_id not in self.claimed
        self.claimed.add(update_id)
        return {"success": True, "created": created, "update_key": update_id}, 201

    def bind_owner(self, user, chat, **kwargs):
        return {"binding_id": "OWNER", "thread_id": "THREAD", "telegram_chat_id": chat}, 200

    def complete_update(self, key, **kwargs):
        self.completions.append((key, kwargs))
        return {"success": True}, 200

    def record_message(self, thread_id, role, content, **kwargs):
        self.messages.append({"thread_id": thread_id, "role": role, "content": content, **kwargs})
        return {"success": True, "message_id": "MSG-" + str(len(self.messages))}, 201

    def recent_context(self, thread_id):
        return {"success": True, "open_context": {}, "messages": []}, 200

    def record_intent(self, thread_id, message_id, intent):
        self.intents.append(intent)
        return {"intent_id": "INTENT"}, 201


class EmailFeedbackRuntimeTests(unittest.TestCase):
    def setUp(self):
        names = {"modules": module("modules"), "modules.charlie": module("modules.charlie")}
        for value in names.values():
            value.__path__ = []
        names["modules.charlie.environment"] = module("modules.charlie.environment", alias_environment=lambda value: value)
        names["modules.charlie.private_media"] = module("modules.charlie.private_media",
            normalize_private_media=lambda payload: [], transcribe_voice=forbidden)
        names["modules.charlie.private_executive"] = module("modules.charlie.private_executive", **{
            key: forbidden for key in ("build_executive_plan", "build_schedulable_read", "compose_executive_reply",
                "context_after_plan", "run_executive_plan")})
        names["modules.charlie.private_planner"] = module("modules.charlie.private_planner",
            plan_owner_intent=lambda text, context, **kwargs: {"type": "help", "args": {}, "confidence": 1})
        imports = ("bind_owner", "claim_update", "complete_update", "create_approval_bundle", "decide_bundle",
            "recent_context", "record_intent", "record_message", "record_tool_execution", "stable_id",
            "remember_preference", "update_thread_context", "request_private_ceo_wake", "qualify_private_scheduled_read")
        names["modules.charlie.private_store"] = module("modules.charlie.private_store", **{key: forbidden for key in imports})
        names["modules.charlie.private_tools"] = module("modules.charlie.private_tools",
            TOOL_FOR_INTENT={}, execute_private_tool=forbidden)
        names["modules.charlie.private_response"] = module("modules.charlie.private_response",
            build_executive_response_packet=lambda text, **kwargs: {"text": text})
        names["modules.charlie.executive_store"] = module("modules.charlie.executive_store", record_capability_outcome=forbidden)
        names["modules.charlie.email_store"] = module("modules.charlie.email_store",
            email_feedback_items=descriptors, email_feedback_keyboard=keyboard,
            render_email_card=lambda item: "EMAIL\nFrom: " + item["sender"] + "\nSubject: " + item["subject"]
                + "\n\nSummary\n" + item["summary"] + "\n\nSuggested next step\n" + item["next_action"])
        self.modules = patch.dict(sys.modules, names)
        self.modules.start()
        self.addCleanup(self.modules.stop)
        policy_path = ROOT / "modules/charlie/private_policy.py"
        # In a repository run this is the unchanged real policy. An isolated
        # proposal supplies the exact immutable policy beside the tested source.
        load_source("modules.charlie.private_policy", policy_path)
        self.runtime = load_source("modules.charlie.private_runtime", ROOT / "modules/charlie/private_runtime.py")
        self.store, self.sent, self.calls, self.answers = Store(), [], [], []
        self.resolved = {"success": True, "item": dict(ITEM), "email_items": [dict(DESCRIPTOR)]}
        self.read_status = 200
        self.runtime.execute_private_tool = self.tool

    def tool(self, intent, args, context):
        self.calls.append((intent, args, context))
        if intent == "read_email_feedback":
            return self.resolved, self.read_status
        if intent == "record_email_feedback":
            return {"success": True, "status": "email_feedback_retained"}, 200
        raise AssertionError("No arbitrary tool or completion call is allowed")

    def sender(self, chat, text, **kwargs):
        self.sent.append({"chat": chat, "text": text, **kwargs})
        return {"success": True, "status": "private_telegram_sent", "telegram_message_id": 900 + len(self.sent),
            "telegram_chat_id": chat, "telegram_date": 1_800_000_000}, 200

    def callback(self, action="details", update="1"):
        return {"update_id": update, "callback_query": {"id": "cb-" + update, "from": {"id": 7},
            "data": f"ef:{WORK}:{VERSION}:{action}",
            "message": {"message_id": 44, "chat": {"id": 7, "type": "private"}}}}

    def message(self, text="A useful note", origin=44, update="2"):
        value = {"update_id": update, "message": {"message_id": 88, "text": text,
            "from": {"id": 7}, "chat": {"id": 7, "type": "private"}}}
        if origin is not None:
            value["message"]["reply_to_message"] = {"message_id": origin}
        return value

    def run_update(self, value, sender=None):
        return self.runtime.handle_private_telegram_webhook(value, HEADERS, environ=ENV,
            store=self.store, sender=sender or self.sender,
            callback_answerer=lambda callback_id, **kwargs: self.answers.append(callback_id))

    def test_details_is_bound_to_actual_origin_and_retains_verified_reply_receipt(self):
        result, status = self.run_update(self.callback())
        self.assertEqual(status, 200)
        self.assertIn("EMAIL\nFrom:", result["reply"])
        self.assertEqual(self.calls[0][2]["telegram_message_id"], 44)
        self.assertEqual(self.calls[0][1], {"work_item_id": WORK, "expected_version": VERSION})
        saved = self.store.messages[-1]
        self.assertEqual(saved["telegram_message_id"], "901")
        self.assertEqual(saved["metadata"]["email_items"], [DESCRIPTOR])
        self.assertEqual(saved["metadata"]["delivery_receipt"]["telegram_message_id"], 901)

    def test_duplicate_callback_does_not_repeat_feedback_or_send(self):
        self.run_update(self.callback("useful"))
        result, status = self.run_update(self.callback("useful"))
        self.assertEqual(result["status"], "duplicate_update_ignored")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([x[0] for x in self.calls], ["read_email_feedback", "record_email_feedback"])

    def test_wrong_owner_chat_and_group_are_rejected_before_target_lookup(self):
        for mutation in ("actor", "chat", "group"):
            request = self.callback(update=mutation)
            if mutation == "actor": request["callback_query"]["from"]["id"] = 99
            if mutation == "chat": request["callback_query"]["message"]["chat"]["id"] = 99
            if mutation == "group": request["callback_query"]["message"]["chat"]["type"] = "group"
            result, _ = self.run_update(request)
            self.assertEqual(result["status"], "unauthorized_update_ignored")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.claimed, set())

    def test_unknown_action_and_malformed_version_never_run_a_tool(self):
        for value in ("ef:" + WORK + ":" + VERSION + ":send_email", "ef:" + WORK + ":bad:useful"):
            request = self.callback(update=value)
            request["callback_query"]["data"] = value
            self.assertEqual(self.run_update(request)[1], 400)
        self.assertEqual(self.calls, [])

    def test_stale_origin_refuses_action_and_keeps_feedback_unrecorded(self):
        self.resolved, self.read_status = {"success": False, "status": "email_feedback_stale"}, 409
        result, _ = self.run_update(self.callback("useful"))
        self.assertIn("out of date", result["reply"])
        self.assertEqual([x[0] for x in self.calls], ["read_email_feedback"])
        self.assertFalse(any(x["role"] == "owner" for x in self.store.messages))

    def test_quick_feedback_records_exact_owner_message_without_completing_work(self):
        for action in ("useful", "irrelevant"):
            self.run_update(self.callback(action, update=action))
            intent, args, context = self.calls[-1]
            self.assertEqual(intent, "record_email_feedback")
            self.assertEqual(args["kind"], action)
            self.assertEqual(args["work_item_id"], WORK)
            self.assertTrue(context["source_message_id"].startswith("MSG-"))
        self.assertNotIn("done", " ".join(x["text"] for x in self.sent).lower())
        self.assertFalse(self.store.intents)

    def test_add_feedback_uses_force_reply_and_exact_delivery_context(self):
        self.run_update(self.callback("note"))
        self.assertTrue(self.sent[-1]["reply_markup"]["force_reply"])
        self.assertIn("Reply to this message", self.sent[-1]["text"])
        self.assertEqual(self.store.messages[-1]["metadata"]["email_items"], [DESCRIPTOR])
        self.assertEqual([x[0] for x in self.calls], ["read_email_feedback"])

    def test_typed_email_reply_records_note_against_unique_target_without_model(self):
        result, status = self.run_update(self.message("Please keep watching this supplier."))
        self.assertEqual(status, 200)
        self.assertIn("Feedback saved", result["reply"])
        self.assertEqual(self.calls[-1][1]["note"], "Please keep watching this supplier.")
        self.assertEqual(self.calls[-1][2]["source_message_id"], "MSG-1")
        self.assertEqual(self.store.intents, [])

    def test_normal_unthreaded_message_keeps_existing_planner(self):
        result, status = self.run_update(self.message("Help", origin=None))
        self.assertEqual(status, 200)
        self.assertIn("private executive interface", result["reply"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.intents[0]["type"], "help")

    def test_reply_to_non_email_keeps_existing_planner(self):
        self.resolved, self.read_status = {"success": False, "status": "email_feedback_not_target"}, 404
        result, status = self.run_update(self.message("Help"))
        self.assertEqual(status, 200)
        self.assertEqual(self.store.intents[0]["type"], "help")
        self.assertEqual([x[0] for x in self.calls], ["read_email_feedback"])

    def test_reply_to_multi_email_brief_cannot_choose_an_arbitrary_item(self):
        self.resolved, self.read_status = {"success": False, "status": "email_feedback_ambiguous"}, 409
        result, _ = self.run_update(self.message())
        self.assertIn("more than one email", result["reply"])
        self.assertEqual([x[0] for x in self.calls], ["read_email_feedback"])
        self.assertEqual(self.store.intents, [])

    def test_feedback_size_limit_never_silently_truncates_or_records_partial_note(self):
        result, _ = self.run_update(self.message("x" * 1201))
        self.assertIn("1,200", result["reply"])
        self.assertEqual([x[0] for x in self.calls], ["read_email_feedback"])

    def test_malformed_provider_receipt_never_creates_reply_target(self):
        def malformed(chat, text, **kwargs):
            self.sent.append({"text": text})
            return {"success": True, "telegram_message_id": 111, "telegram_chat_id": "wrong", "telegram_date": 10}, 200
        result, status = self.run_update(self.callback("note"), sender=malformed)
        self.assertEqual(status, 503)
        self.assertEqual(result["status"], "email_reply_delivery_unverified")
        self.assertFalse(result["retry_permitted"])
        saved = self.store.messages[-1]
        self.assertNotIn("delivery_receipt", saved["metadata"])
        self.assertNotIn("email_items", saved["metadata"])
        self.assertNotIn("telegram_message_id", saved)

    def test_sent_card_with_unknown_canonical_retention_never_claims_ready_or_resends(self):
        original = self.store.record_message
        def unknown(thread_id, role, content, **kwargs):
            if role == "charlie":
                return {"success": False, "status": "message_write_unknown"}, 503
            return original(thread_id, role, content, **kwargs)
        self.store.record_message = unknown
        request = self.callback("note")
        result, status = self.run_update(request)
        self.assertEqual(status, 503)
        self.assertEqual(result["status"], "email_reply_retention_unknown")
        self.assertTrue(result["provider_receipt_verified"])
        self.assertTrue(result["reconciliation_required"])
        self.assertFalse(result["retry_permitted"])
        self.assertEqual(result["delivery_receipt"]["telegram_message_id"], 901)
        duplicate, _ = self.run_update(request)
        self.assertEqual(duplicate["status"], "duplicate_update_ignored")
        self.assertEqual(len(self.sent), 1)

    def test_ordinary_reply_retains_legacy_behavior_when_message_store_is_unavailable(self):
        binding = {"binding_id": "OWNER", "thread_id": "THREAD", "telegram_chat_id": "7"}
        self.store.record_message = lambda *args, **kwargs: ({"success": False}, 503)
        result, status = self.runtime._reply(binding, "ordinary reply", self.store, self.sender, "legacy", [], ENV)
        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "private_charlie_replied")

    def test_sent_card_retention_exception_is_uncertain_without_a_second_send(self):
        def raised(*args, **kwargs):
            raise ConnectionError("synthetic unknown retention")
        self.store.record_message = raised
        result, status = self.run_update(self.callback("details"))
        self.assertEqual(status, 503)
        self.assertEqual(result["status"], "email_reply_retention_unknown")
        self.assertFalse(result["retry_permitted"])
        self.assertEqual(len(self.sent), 1)

    def test_descriptor_validation_happens_before_provider_send(self):
        binding = {"binding_id": "OWNER", "thread_id": "THREAD", "telegram_chat_id": "7"}
        with self.assertRaises(ValueError):
            self.runtime._reply(binding, "invalid", self.store, self.sender, "bad", [], ENV,
                                email_items=[{"bad": "data"}])
        self.assertEqual(self.sent, [])


class EmailFeedbackSelectorTests(unittest.TestCase):
    def test_router_only_adds_ef_to_existing_private_callback_dispatch(self):
        source = (ROOT / "modules/charlie/routes.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        route = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name == "charlie_build_relay_telegram_webhook_route")
        route.decorator_list = []
        calls = []
        request = types.SimpleNamespace(headers={}, get_json=lambda **kwargs: {
            "callback_query": {"data": "ef:" + WORK + ":" + VERSION + ":note"}})
        scope = {"request": request, "private_policy": lambda: {"explicitly_enabled": True},
            "handle_private_telegram_webhook": lambda *args, **kwargs: (calls.append("private") or {"ok": True}, 200),
            "handle_charlie_telegram_webhook": forbidden, "jsonify": lambda value: value}
        exec(compile(ast.Module(body=[route], type_ignores=[]), "<actual-private-router>", "exec"), scope)
        self.assertEqual(scope[route.name]()[1], 200)
        self.assertEqual(calls, ["private"])
        self.assertIn('callback_data.startswith(("cp:", "aw:", "ef:"))', source)

    def test_tool_requires_delivery_and_actual_owner_message_before_store_write(self):
        tree = ast.parse((ROOT / "modules/charlie/private_tools.py").read_text(encoding="utf-8"))
        node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_email_feedback")
        scope = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<actual-feedback-tool>", "exec"), scope)
        function = scope["_email_feedback"]
        self.assertEqual(function("email_feedback_record", {}, {})[1], 403)
        calls = []
        names = {"modules.charlie.admin_work": module("modules.charlie.admin_work",
            resolve_email_feedback=lambda *args, **kwargs: ({"success": True}, 200),
            record_email_feedback=lambda *args, **kwargs: (calls.append((args, kwargs)) or {"success": True}, 200))}
        with patch.dict(sys.modules, names):
            context = {"binding_id": "OWNER", "telegram_chat_id": "7", "telegram_message_id": 44}
            self.assertEqual(function("email_feedback_record", {}, context)[1], 403)
            context["source_message_id"] = "MSG-OWNER"
            result, status = function("email_feedback_record", {"kind": "useful", "work_item_id": WORK,
                "expected_version": VERSION}, context)
        self.assertEqual(status, 200)
        self.assertEqual(calls[0][0], ("OWNER", "7", 44))
        self.assertEqual(calls[0][1]["owner_message_id"], "MSG-OWNER")
        self.assertEqual(calls[0][1]["kind"], "useful")


if __name__ == "__main__":
    unittest.main()
