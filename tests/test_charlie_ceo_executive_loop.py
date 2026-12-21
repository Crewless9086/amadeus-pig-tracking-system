"""Focused actual-source tests. All product/DB/provider boundaries are synthetic."""
import ast
import builtins
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import types
import unittest
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {name: (ROOT / "modules/charlie" / (name + ".py")).read_text(encoding="utf-8")
    for name in ("private_executive", "private_briefing", "private_runtime", "private_store", "private_tools", "private_planner")}
TOOLS = ast.literal_eval(next(node.value for node in ast.parse(SOURCES["private_tools"]).body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "TOOL_FOR_INTENT" for t in node.targets)))


def functions(name, namespace, constants=()):
    selected = []
    for node in ast.parse(SOURCES[name]).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            if name == "private_runtime" and node.name not in {"_handle_message", "_handle_email_reply",
                    "_email_feedback_context", "_email_feedback_failure"}:
                continue
            selected.append(node)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in constants for t in node.targets):
            selected.append(node)
    code = ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[]))
    exec(compile(code, str(ROOT / "modules/charlie" / (name + ".py")), "exec"), namespace)
    return namespace


def executive():
    ns = {"datetime": datetime, "timezone": timezone, "json": json, "hashlib": hashlib, "re": re,
        "TOOL_FOR_INTENT": TOOLS, "authority_for_intent": lambda name, *a, **k: {"allowed": name.startswith("read_")},
        "capability_metadata": lambda name: {"required_args": []}, "MAX_INITIAL_TOOLS": 5}
    return functions("private_executive", ns, ("CEO_SCHEDULABLE_READ_RESOURCES", "_CEO_TARGET_ARGS"))


class Guard:
    def __init__(self): self.allowed = True; self.seconds = 80
    def __call__(self): return self.allowed
    def remaining_seconds(self): return self.seconds


class Cursor:
    def __init__(self, *, one=(), many=()): self.one = list(one); self.many = list(many); self.calls = []
    def execute(self, query, params=None): self.calls.append((query, params))
    def fetchone(self): return self.one.pop(0)
    def fetchall(self): return self.many.pop(0)
    def __enter__(self): return self
    def __exit__(self, *args): return False


class Connection:
    def __init__(self, cursor): self.value = cursor
    def cursor(self): return self.value
    def __enter__(self): return self
    def __exit__(self, *args): return False


class LoopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.exec = executive()

    def setUp(self):
        self.stack = contextlib.ExitStack()
        for target in ("builtins.open", "socket.socket", "subprocess.Popen", "subprocess.run", "urllib.request.urlopen"):
            self.stack.enter_context(patch(target, side_effect=AssertionError("forbidden_io:" + target)))
        self.addCleanup(self.stack.close)
        self.lease = {"binding_id": "OWNER-1", "lease_id": "lease-1", "generation": 3, "instance_id": "host", "process_nonce": "nonce"}
        self.goal = {"goal_id": "GOAL-1", "title": "Operational CEO", "objective": "Deliver a verified operational result", "priority": 90,
            "success_metrics": ["Observed live result"], "constraints": ["Preserve current controls"]}
        self.item = {"type": "core_mission", "mission_id": "CMQ-20261220-01", "goal": "Real outcome", "status": "monitoring"}
        self.now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)

    def descriptor(self, name):
        keys = self.exec["_CEO_TARGET_ARGS"]
        args = {keys[name]: {"mission_id": "CMQ-20261220-01", "work_item_id": "AWI-1", "order_id": "ORD-ABCDEF", "pig_id": "PIG-1", "conversation_id": "123"}[keys[name]]} if name in keys else {}
        return self.exec["build_schedulable_read"]("Check the original item", {"type": name, "args": args, "risk_flags": []}, {}, binding_id="OWNER-1")

    def briefing(self):
        ns = {"datetime": datetime, "timedelta": timedelta, "timezone": timezone, "json": json,
            "build_schedulable_read": self.exec["build_schedulable_read"], "build_executive_plan": self.exec["build_executive_plan"],
            "CEO_SCHEDULABLE_READ_RESOURCES": self.exec["CEO_SCHEDULABLE_READ_RESOURCES"],
            "reconcile_ceo_portfolio": self.exec["reconcile_ceo_portfolio"], "render_ceo_portfolio": self.exec["render_ceo_portfolio"],
            "_CEO_READ_TYPES": frozenset(self.exec["CEO_SCHEDULABLE_READ_RESOURCES"]), "_CEO_SLOT_WINDOW": timedelta(minutes=15)}
        from zoneinfo import ZoneInfo
        ns["ZoneInfo"] = ZoneInfo
        return functions("private_briefing", ns, ("_CEO_GOAL_READS", "_CEO_PAYLOAD_VERSION"))

    def fake_modules(self, store=None, reconcile=None):
        modules = types.ModuleType("modules"); modules.__path__ = []
        charlie = types.ModuleType("modules.charlie"); charlie.__path__ = []
        charlie.executive_store = store or types.SimpleNamespace()
        runtime = types.ModuleType("modules.charlie.executive_runtime")
        runtime.reconcile_ceo_delegated_work = reconcile
        return patch.dict(sys.modules, {"modules": modules, "modules.charlie": charlie,
            "modules.charlie.executive_store": charlie.executive_store, "modules.charlie.executive_runtime": runtime})

    def test_closed_descriptor_covers_all_existing_reads_and_preserves_exact_target(self):
        reads = {name for name in TOOLS if name.startswith("read_")}
        # Delivered-card feedback is manual-only; never widen automatic scope.
        manual_only = {"read_email_feedback"}
        self.assertLessEqual(manual_only, reads)
        for name in manual_only:
            self.assertNotIn(name, self.exec["CEO_SCHEDULABLE_READ_RESOURCES"])
            with self.assertRaisesRegex(ValueError, "scheduled_read_binding_or_capability_required"):
                self.descriptor(name)
        reads -= manual_only
        self.assertEqual(reads, set(self.exec["CEO_SCHEDULABLE_READ_RESOURCES"]))
        for name in sorted(reads):
            with self.subTest(read=name):
                descriptor = self.descriptor(name)
                self.assertEqual(descriptor["capability"], name)
                self.assertEqual(descriptor["binding_id"], "OWNER-1")
                self.assertEqual(len(descriptor["subject_sha256"]), 64)
                ns = self.briefing()
                item = {"binding_id": "OWNER-1", "read_spec": descriptor["read_spec"], "resource_id": descriptor["resource_id"], "read_subject_sha256": descriptor["subject_sha256"]}
                policy = {"scope": {"allowed_capabilities": [name], "allowed_resource_ids": [descriptor["resource_id"]]}}
                self.assertEqual(ns["_ceo_read_plan"](item, self.lease, policy)[1:], (name, descriptor["resource_id"]))
                item["read_spec"]["subject"] = {"type": "different"}
                with self.assertRaises(ValueError): ns["_ceo_read_plan"](item, self.lease, policy)
        for args in ({"mission_id": "CMQ-1", "command": "do anything"}, {}):
            with self.assertRaises(ValueError):
                self.exec["build_schedulable_read"]("read", {"type": "read_mission", "args": args}, {}, binding_id="OWNER-1")

    def test_portfolio_uses_charter_and_only_canonical_outcome_metric_evidence(self):
        function = self.exec["reconcile_ceo_portfolio"]
        delivered = {"goal_id": "GOAL-1", "mission_id": self.item["mission_id"], "status": "pr_ready", "next_action": "Verify live result", "verified_outcome": False}
        value = function([self.goal], [self.item], [delivered], observed_at=self.now.isoformat(), scope_complete=True)
        self.assertEqual(value["goals"][0]["objective"], self.goal["objective"])
        self.assertEqual(value["goals"][0]["constraints"], self.goal["constraints"])
        self.assertEqual(value["goals"][0]["status"], "open")
        self.assertIn("success_metrics_require_canonical_outcome_evidence", value["goals"][0]["waiting_reasons"])
        verified = {**delivered, "verified_outcome": True, "outcome_evidence_id": "EVIDENCE-1", "success_metric_evidence": [{"metric": "Observed live result", "satisfied": True, "outcome_evidence_id": "EVIDENCE-1"}]}
        value = function([self.goal], [self.item], [verified], observed_at=self.now.isoformat(), scope_complete=True)
        self.assertEqual(value["goals"][0]["status"], "verified_outcome")
        self.assertTrue(value["commitments"][0]["ceo_assessment"]["verified_outcome"])
        self.assertFalse(value["business_completion_claim"])
        held = function([self.goal], [self.item], [verified], observed_at=self.now.isoformat(), scope_complete=False, continuation="page-2")
        self.assertEqual(held["goals"][0]["status"], "open")
        with self.assertRaises(ValueError): function([self.goal], [], [{"goal_id": "OTHER"}], observed_at=self.now.isoformat(), scope_complete=True)

    def test_actual_sweep_invokes_reconciliation_once_and_unknown_stops_followups(self):
        for mode in ("complete", "continuing", "unknown"):
            with self.subTest(mode=mode):
                ns = self.briefing(); calls = []; saved = []; guard = Guard()
                snapshot = {"thread_id": "THREAD-1", "chat_id": "123", "scheduled": [], "legacy_count": 0,
                    "observed_at": self.now, "commitments": [self.item], "goals": [self.goal], "goal_source_sha256": "g"*64}
                ns["_ceo_snapshot"] = lambda *a: snapshot
                ns["_ceo_save_portfolio"] = lambda *a: saved.append(a[4])
                ns["_ceo_goal_observation"] = lambda *a: ({"goal_id": "GOAL-1", "source_type": "goal_domain_read", "status": "observed", "verified_outcome": False}, 0)
                def reconcile(*args, **kwargs):
                    calls.append(kwargs)
                    return {"success": True, "reconciliation_required": mode == "unknown", "counts": {}, "work": [], "scope_complete": mode == "complete", "continuation": None if mode == "complete" else "later"}
                with self.fake_modules(reconcile=reconcile):
                    result = ns["run_ceo_work"](self.lease, {"policy_id": "POLICY-1", "scope_sha256": "s"*64, "scope": {"binding_id": "OWNER-1", "allowed_goal_ids": ["GOAL-1"], "allowed_capabilities": [], "allowed_resource_ids": []}, "activated_at": self.now.isoformat()}, guard=guard, sweep_due=True)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["candidates"][0]["mission_id"], self.item["mission_id"])
                if mode == "unknown":
                    self.assertTrue(result["reconciliation_required"]); self.assertEqual(saved, [])
                else:
                    self.assertEqual(result["sweep_completed"], mode == "complete")
                    self.assertEqual(len(saved), 1)
                    self.assertEqual(saved[0]["commitments"][0]["mission_id"], self.item["mission_id"])

    def test_actual_portfolio_write_preserves_context_and_cas_refuses_changed_commitment(self):
        for changed in (False, True):
            ns = self.briefing()
            current = {"commitments": [{**self.item, "status": "changed"}] if changed else [self.item], "scheduled_reads_v1": [{"status": "delivery_uncertain"}], "owner_value": "retained"}
            goal_rows = [("GOAL-1", "Operational CEO", "active", 90, self.goal["objective"], "engineering", self.goal["success_metrics"], self.goal["constraints"])]
            cursor = Cursor(one=[(current,), ("THREAD-1",)], many=[goal_rows])
            ns["_ceo_connection"] = lambda db: Connection(cursor)
            ns["_ceo_fence"] = lambda *a: None
            ns["_ceo_thread"] = lambda *a: None
            portfolio = self.exec["reconcile_ceo_portfolio"]([self.goal], [self.item], [], observed_at=self.now.isoformat(), scope_complete=True)
            call = lambda: ns["_ceo_save_portfolio"](None, self.lease, {"scope": {"allowed_goal_ids": ["GOAL-1"]}}, {"thread_id": "THREAD-1", "commitments": [self.item], "goal_source_sha256": ns["_ceo_digest"](goal_rows)}, portfolio, {})
            if changed:
                with self.assertRaises(ValueError): call()
                self.assertEqual(len(cursor.calls), 1)
            else:
                call(); query, params = cursor.calls[-1]
                self.assertIn("cycle_deadline_at>clock_timestamp()", query)
                self.assertIn("lease_until>clock_timestamp()", query)
                state = json.loads(params["context"])
                self.assertEqual(state["owner_value"], "retained")
                self.assertEqual(state["scheduled_reads_v1"][0]["status"], "delivery_uncertain")
                self.assertIn("ceo_portfolio_v1", state)

    def test_followup_promise_requires_flag_current_qualification_and_bound_goal(self):
        class Store:
            def __init__(self, allowed): self.allowed = allowed; self.qualifications = 0; self.saved = []
            def record_message(self, *a, **k): return {"message_id": "MSG-1"}, 200
            def recent_context(self, *a): return {"success": True, "open_context": {}}, 200
            def record_intent(self, *a): return {"intent_id": "INTENT-1"}, 200
            def qualify_private_scheduled_read(self, *a, **k):
                self.qualifications += 1
                return {"allowed": self.allowed, "binding_id": "OWNER-1", "goal_id": "GOAL-1", "policy_id": "POLICY-1", "scope_hash": "a"*64}, 200 if self.allowed else 403
            def update_thread_context(self, *a, **k): self.saved.append(k["append_scheduled_read"]); return {"success": True}, 200
            def record_tool_execution(self, *a, **k): pass
        for flag, allowed in ((False, True), (True, False), (True, True)):
            store = Store(allowed); ns = {"datetime": datetime, "timedelta": timedelta, "timezone": timezone,
                "normalize_private_media": lambda p: [], "build_schedulable_read": self.exec["build_schedulable_read"],
                "stable_id": lambda *a: "FOLLOWUP-1", "authority_for_intent": lambda *a, **k: {"allowed": True, "tier": "auto"},
                "_reply": lambda b, text, *a, **k: ({"summary": text}, k.get("status_code", 200))}
            def planner(text, context, **kwargs):
                return ({"type": "schedule_follow_up", "confidence": 1, "args": {"request": "CORE status", "delay_minutes": 1}, "explicit_owner_command": True}
                    if text == "check later" else {"type": "read_core_status", "confidence": 1, "args": {}, "risk_flags": []})
            ns["plan_owner_intent"] = planner
            functions("private_runtime", ns)
            result, _ = ns["_handle_message"]({"update_id": 1, "message": {"text": "check later"}}, {"binding_id": "OWNER-1", "thread_id": "THREAD-1"}, store, None, {"CHARLIE_CEO_WORKER_ENABLED": "1"} if flag else {})
            self.assertEqual(store.qualifications, int(flag))
            self.assertEqual(len(store.saved), int(flag and allowed))
            self.assertEqual("I will check" in result["summary"], flag and allowed)
            if store.saved:
                self.assertEqual(store.saved[0]["goal_id"], "GOAL-1")
                self.assertEqual(store.saved[0]["source_message_id"], "MSG-1")
                self.assertEqual(store.saved[0]["resource_id"], "core_repository:Crewless9086/amadeus-pig-tracking-system")

    def test_cadence_uses_meaningful_portfolio_render_and_monday_slot(self):
        ns = self.briefing()
        slot = ns["_ceo_cadence_slot"](datetime(2026, 12, 21, 5, 5, tzinfo=timezone.utc), datetime(2026, 12, 20, tzinfo=timezone.utc))
        self.assertEqual(slot["event_type"], "private_ceo_weekly_review")
        self.assertIsNone(ns["_ceo_cadence_slot"](datetime(2026, 12, 21, 5, 16, tzinfo=timezone.utc), self.now))
        portfolio = self.exec["reconcile_ceo_portfolio"]([self.goal], [self.item], [], observed_at=self.now.isoformat(), scope_complete=False, continuation="next")
        text = "\n".join(self.exec["render_ceo_portfolio"](portfolio))
        self.assertIn("No qualified next action is currently recorded", text)
        self.assertIn("continuing", text)

    def test_existing_interactive_farm_and_pig_behavior_is_preserved(self):
        calls = []
        ns = {"get_sales_availability": lambda: self.fail("newautomaticfallback"), "get_pig_detail": lambda pig: self.fail("newautomaticfallback"),
            "delegate_to_agent": lambda agent, payload, **kwargs: (calls.append((agent, payload)) or ({"success": True}, 200))}
        functions("private_tools", ns)
        self.assertEqual(ns["_farm_status"]({}, None)[1], 200)
        self.assertEqual(ns["_pig"]({"pig_id": "PIG-1"}, None)[1], 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1]["subject"], {"type": "pig", "pig_id": "PIG-1"})

    def test_canonical_read_evidence_types_hash_without_coercing_unknown_objects(self):
        from decimal import Decimal
        from datetime import date
        ns = self.briefing()
        value = {"amount": Decimal("12.50"), "date": date(2026, 12, 21), "observed": self.now}
        self.assertEqual(len(ns["_ceo_digest"](value)), 64)
        with self.assertRaises((ValueError, TypeError)): ns["_ceo_digest"]({"amount": Decimal("NaN")})
        with self.assertRaises(TypeError): ns["_ceo_digest"]({"arbitrary": object()})

    def test_domain_evidence_requires_exact_current_read_command_and_no_generic_action(self):
        ns = self.briefing(); calls = []; guard = Guard()
        ns["_ceo_connection"] = lambda db: Connection(Cursor())
        ns["_ceo_fence"] = lambda *a: None
        ns["_ceo_reserve"] = lambda *a: (calls.append(("reserve", a[3:])) or {"created": True, "command_id": "COMMAND-1"})
        ns["_ceo_read"] = lambda *a, **k: ([{"intent_type": "read_orders_status", "success": True, "status": 200, "source_of_truth": "canonical orders", "result": {"summary": "Two verified open orders"}}], "Two verified open orders")
        ns["_ceo_complete_read"] = lambda *a: calls.append(("complete", a[2]))
        store = types.SimpleNamespace(verify_ceo_private_read=lambda *a, **k: {"allowed": True})
        goal = {**self.goal, "business_area": "orders"}
        policy = {"scope": {"allowed_capabilities": ["read_orders_status"], "allowed_resource_ids": ["orders:portfolio"]}}
        row, used = ns["_ceo_goal_observation"](store, self.lease, policy, {"observed_at": self.now, "goal_source_sha256": "g"*64}, goal, guard, {})
        self.assertEqual(used, 1); self.assertEqual(row["resource_id"], "orders:portfolio")
        self.assertEqual(calls[0][1][:3], ("read_orders_status", "orders:portfolio", "GOAL-1"))
        self.assertFalse(row["verified_outcome"]); self.assertEqual(row["current_evidence"][0]["summary"], "Two verified open orders")
        calls.clear(); policy["scope"]["allowed_resource_ids"] = []
        held, used = ns["_ceo_goal_observation"](store, self.lease, policy, {"observed_at": self.now}, goal, guard, {})
        self.assertEqual((held["status"], used, calls), ("held", 0, []))

    def test_real_continuation_is_reused_and_source_change_discards_old_observations(self):
        for changed in (False, True):
            ns = self.briefing(); saved = []; calls = []
            policy = {"policy_id": "POLICY-1", "scope_sha256": "s"*64, "scope": {"binding_id": "OWNER-1", "allowed_goal_ids": ["GOAL-1"], "allowed_capabilities": [], "allowed_resource_ids": []}, "activated_at": self.now.isoformat()}
            cursor = {"version": "charlie_ceo_delegation_page_v1", "binding_id": "OWNER-1", "source_watermark": "w"*64}
            old = {"goal_id": "GOAL-1", "work_item_id": "OLD-AWI", "status": "running"}
            previous = {"policy_id": "POLICY-1", "scope_sha256": "s"*64, "goal_source_sha256": "g"*64,
                "scope_complete": False, "delegation_continuation": cursor, "goal_after_id": "GOAL-1", "work": [old]}
            snapshot = {"thread_id": "THREAD-1", "chat_id": "123", "scheduled": [], "legacy_count": 0, "observed_at": self.now,
                "commitments": [self.item], "goals": [self.goal], "goal_source_sha256": "g"*64, "portfolio": previous}
            ns["_ceo_save_portfolio"] = lambda *a: saved.append(a[4])
            ns["_ceo_goal_observation"] = lambda *a: ({"goal_id": "GOAL-1", "source_type": "goal_domain_read", "status": "observed"}, 0)
            def reconcile(*a, **kwargs):
                calls.append(kwargs)
                return {"success": True, "scope_complete": True, "source_changed": changed, "work": [], "counts": {}, "continuation": None}
            with self.fake_modules(reconcile=reconcile):
                portfolio, result = ns["_ceo_reconcile_portfolio"](None, self.lease, policy, snapshot, Guard(), {})
            self.assertEqual(calls[0]["continuation"], cursor)
            self.assertEqual(any(row.get("work_item_id") == "OLD-AWI" for row in portfolio["work"]), not changed)
            if changed: self.assertFalse(portfolio["scope_complete"])

    def test_changed_goal_charter_refuses_final_write(self):
        ns = self.briefing(); current = {"commitments": [self.item]}
        cursor = Cursor(one=[(current,)], many=[[('GOAL-1', 'changed', 'active', 90, 'different objective', 'orders', ['new metric'], [])]])
        ns["_ceo_connection"] = lambda db: Connection(cursor)
        ns["_ceo_fence"] = lambda *a: None; ns["_ceo_thread"] = lambda *a: None
        with self.assertRaisesRegex(ValueError, "goal_charter_source_changed"):
            ns["_ceo_save_portfolio"](None, self.lease, {"scope": {"allowed_goal_ids": ["GOAL-1"]}},
                {"thread_id": "THREAD-1", "commitments": [self.item], "goal_source_sha256": "old"}, {"commitments": [self.item]}, {})
        self.assertFalse(any(query.lstrip().startswith("update") for query, params in cursor.calls))

    def test_goal_pages_reach_later_responsibilities_without_repeating_first_page(self):
        ns = self.briefing(); calls = []; saved = []
        goals = [{**self.goal, "goal_id": "GOAL-" + str(index), "business_area": "orders"} for index in (1, 2, 3)]
        policy = {"policy_id": "POLICY-1", "scope_sha256": "s"*64, "scope": {"binding_id": "OWNER-1", "allowed_goal_ids": [goal["goal_id"] for goal in goals], "allowed_capabilities": ["read_orders_status"], "allowed_resource_ids": ["orders:portfolio"]}, "activated_at": self.now.isoformat()}
        snapshot = {"thread_id": "THREAD-1", "chat_id": "123", "scheduled": [], "legacy_count": 0, "observed_at": self.now,
            "commitments": [], "goals": goals, "goal_source_sha256": "g"*64}
        ns["_ceo_save_portfolio"] = lambda *a: saved.append(a[4])
        def observation(store, lease, policy, snapshot, goal, guard, db):
            calls.append(goal["goal_id"])
            return {"goal_id": goal["goal_id"], "source_type": "goal_domain_read", "status": "observed", "command_id": "COMMAND-" + goal["goal_id"]}, 1
        ns["_ceo_goal_observation"] = observation
        def reconcile(*a, **k): return {"success": True, "scope_complete": True, "work": [], "counts": {}, "continuation": None}
        with self.fake_modules(reconcile=reconcile):
            first, counts = ns["_ceo_reconcile_portfolio"](None, self.lease, policy, snapshot, Guard(), {})
            self.assertEqual(calls, ["GOAL-1", "GOAL-2"]); self.assertFalse(first["scope_complete"])
            snapshot["portfolio"] = first
            final, counts = ns["_ceo_reconcile_portfolio"](None, self.lease, policy, snapshot, Guard(), {})
        self.assertEqual(calls, ["GOAL-1", "GOAL-2", "GOAL-3"])
        self.assertTrue(final["scope_complete"])
        self.assertEqual({row["goal_id"] for row in final["work"]}, {"GOAL-1", "GOAL-2", "GOAL-3"})

    def test_actual_context_merge_preserves_omitted_commitments_and_owned_history(self):
        scheduled = [{"follow_up_id": "F-1", "status": "delivery_uncertain"}, {"follow_up_id": "F-2", "status": "delivered"}]
        current = {"commitments": [self.item, {"type": "prepared_domain_work", "goal": "Old unresolved work", "status": "waiting"}],
            "scheduled_reads_v1": scheduled, "ceo_portfolio_v1": {"source": "fenced"}}
        cursor = Cursor(one=[("OWNER-1", current)], many=[[("THREAD-1",)]])
        ns = {"_connect": lambda *a: Connection(cursor), "_database_url": lambda url: "synthetic", "json": json}
        functions("private_store", ns)
        result, status = ns["update_thread_context"]("THREAD-1", {"commitments": [{**self.item, "status": "monitoring"}], "scheduled_reads_v1": [], "ceo_portfolio_v1": {"source": "stale interactive"}})
        self.assertEqual(status, 200)
        encoded = json.loads(cursor.calls[-1][1]["context"])
        self.assertEqual(len(encoded["commitments"]), 2)
        self.assertEqual(encoded["scheduled_reads_v1"], scheduled)
        self.assertEqual(encoded["ceo_portfolio_v1"], {"source": "fenced"})

    def test_core_semantics_delegate_exact_optional_source_parser_and_keep_natural_ingress(self):
        ns = {"math": __import__("math"), "json": json, "re": re}
        functions("private_planner", ns)
        ns["_protected_action"] = lambda text: None
        ns["_admin_ambiguous"] = lambda text: False
        args = {"repository": "Crewless9086/amadeus-pig-tracking-system", "title": "Bounded repair", "instructions": "Use selected rails", "acceptance_criteria": ["Verified result"], "requested_paths": ["modules/charlie/private_briefing.py"], "model_cost_limit": "0"}
        text = "Please implement this exact task.\n```json\n" + json.dumps({"core_engineering_task": args}) + "\n```"
        result = {"type": "create_admin_work_item", "confidence": 1, "risk_flags": [], "explicit_owner_command": True,
            "administrative_meaning": {"speech_act": "request", "polarity": "affirmative", "conditional": False, "desired_state": "create"},
            "args": {"worker_type": "core_engineering_task", "arguments": args}}
        calls = []
        def parser(actual): calls.append(actual); return args
        with self.fake_modules(store=types.SimpleNamespace(_ceo_source_core_arguments=parser)):
            self.assertEqual(ns["_validated_typed_core_semantics"](text, result)["type"], "create_admin_work_item")
            self.assertEqual(calls, [text])
            result["args"] = {"worker_type": "core_engineering_task", "arguments": {**args, "model_cost_limit": "99"}}
            self.assertEqual(ns["_validated_typed_core_semantics"](text, result)["type"], "clarify")
        natural = "Please fix the approved CEO follow-through on its existing rails."
        natural_result = {**result, "args": {"worker_type": "core_engineering_task", "instructions": natural}}
        self.assertEqual(ns["_validated_typed_core_semantics"](natural, natural_result)["type"], "create_admin_work_item")
        natural_result["args"]["requested_paths"] = ["invented/path.py"]
        self.assertEqual(ns["_validated_typed_core_semantics"](natural, natural_result)["type"], "clarify")

    def test_typed_commitment_never_uses_weaker_legacy_completion_shortcut(self):
        ns = executive(); calls = []
        outcome = types.ModuleType("modules.charlie.outcome_closure")
        outcome.operational_outcome_closure = lambda mission: (calls.append(mission) or {"unfinished": False})
        plan = {"goal": "Real verified outcome", "subject": {}, "existing_commitments": []}
        typed = {"mission_id": "CEO-CORE-1", "status": "done", "metadata": {"ceo_delegation": {"version": "typed"}}}
        with self.fake_modules(), patch.dict(sys.modules, {"modules.charlie.outcome_closure": outcome}):
            result = ns["context_after_plan"](plan, [{"success": True, "result": {"mission": typed}}])
            self.assertEqual(calls, [])
            self.assertEqual(result["commitments"][0]["status"], "delivered_unfinished")
            legacy = {"mission_id": "CMQ-20261220-01", "status": "done", "metadata": {}}
            old = ns["context_after_plan"](plan, [{"success": True, "result": {"mission": legacy}}])
            self.assertEqual(len(calls), 1); self.assertEqual(old["commitments"][0]["status"], "completed")

    def test_new_commitment_cannot_supply_a_fenced_assessment(self):
        owned = {**self.item, "ceo_assessment": {"verified_outcome": False, "source": "fenced"}}
        current = {"commitments": [owned], "scheduled_reads_v1": []}
        cursor = Cursor(one=[("OWNER-1", current)], many=[[("THREAD-1",)]])
        ns = {"_connect": lambda *a: Connection(cursor), "_database_url": lambda url: "synthetic", "json": json}
        functions("private_store", ns)
        result, status = ns["update_thread_context"]("THREAD-1", {"commitments": [{**self.item, "ceo_assessment": {"verified_outcome": True}}, {"type": "prepared_domain_work", "goal": "new", "ceo_assessment": {"verified_outcome": True}}]})
        saved = json.loads(cursor.calls[-1][1]["context"])
        self.assertEqual(status, 200); self.assertEqual(saved["commitments"][0]["ceo_assessment"], owned["ceo_assessment"])
        self.assertNotIn("ceo_assessment", saved["commitments"][1])

    def test_cadence_unknown_stops_all_later_scheduled_work(self):
        moment = datetime(2026, 12, 21, 5, 5, tzinfo=timezone.utc)
        descriptor = self.descriptor("read_core_status")
        due = {"follow_up_id": "FOLLOWUP-1", "source_message_id": "MSG-1", "binding_id": "OWNER-1",
            "goal_id": "GOAL-1", "status": "pending", "due_at": (moment-timedelta(minutes=1)).isoformat(),
            "request": "CORE status", "read_spec": descriptor["read_spec"],
            "resource_id": descriptor["resource_id"], "read_subject_sha256": descriptor["subject_sha256"]}
        policy = {"policy_id": "POLICY-1", "scope_sha256": "s"*64,
            "scope": {"binding_id": "OWNER-1", "allowed_goal_ids": ["GOAL-1"],
                "allowed_capabilities": ["read_core_status"], "allowed_resource_ids": [descriptor["resource_id"]]},
            "activated_at": (moment-timedelta(days=1)).isoformat()}
        for disposition, sweep_due in (("outcome_unknown", False), ("outcome_unknown", True), ("already_recorded", False)):
            with self.subTest(disposition=disposition, sweep_due=sweep_due):
                ns = self.briefing(); calls = {name: [] for name in ("plan", "claim", "read", "finish", "hold")}
                snapshot = {"thread_id": "THREAD-1", "chat_id": "123", "scheduled": [dict(due)],
                    "legacy_count": 0, "observed_at": moment, "commitments": [], "goals": [self.goal], "goal_source_sha256": "g"*64}
                ns["_ceo_snapshot"] = lambda *a: snapshot
                ns["_ceo_cadence"] = lambda *a: (None, int(disposition == "outcome_unknown"), disposition)
                ns["_ceo_reconcile_portfolio"] = lambda *a: ({"scope_complete": True},
                    {"success": True, "counts": {"processed_count": 2}, "private_read_count": 0})
                actual_plan = ns["_ceo_read_plan"]
                def plan(*a): calls["plan"].append(a); return actual_plan(*a)
                def claim(*a): calls["claim"].append(a); return {**due, "read_command_id": "READ-1"}
                def read(*a): calls["read"].append(a); return [{"success": True}], "Observed source"
                def finish(*a): calls["finish"].append(a); return {"created": True}
                def hold(*a): calls["hold"].append(a); return True
                ns.update({"_ceo_read_plan": plan, "_ceo_claim_followup": claim, "_ceo_read": read,
                    "_ceo_finish_followup": finish, "_ceo_hold": hold})
                with self.fake_modules():
                    result = ns["run_ceo_work"](self.lease, policy, guard=Guard(), sweep_due=sweep_due)
                # Assertions occur outside the product's broad exception handler.
                if disposition == "outcome_unknown":
                    self.assertEqual({name: len(value) for name, value in calls.items()}, dict.fromkeys(calls, 0))
                    self.assertEqual(result["status"], "ceo_cadence_outcome_unknown_no_replay")
                    self.assertTrue(result["reconciliation_required"]); self.assertFalse(result["retry_permitted"])
                    self.assertEqual(result["counts"]["failed_count"], 1)
                    self.assertEqual(result["counts"]["processed_count"], 2 if sweep_due else 0)
                    self.assertEqual(result["counts"]["notification_queued_count"], 0)
                else:
                    self.assertTrue(result["success"])
                    self.assertEqual({name: len(value) for name, value in calls.items()},
                        {"plan": 1, "claim": 1, "read": 1, "finish": 1, "hold": 0})
                    self.assertEqual(result["counts"]["notification_queued_count"], 1)
                self.assertFalse(result["sweep_completed"])

    def _cadence_message_harness(self, snapshot, policy, *, refreshed=False):
        ns = self.briefing(); calls = {name: [] for name in ("reserve", "read", "queue", "complete", "reconcile")}
        cursor = Cursor(one=[None])
        ns["_ceo_snapshot"] = lambda *a: snapshot
        ns["_ceo_connection"] = lambda *a: Connection(cursor)
        ns["_ceo_fence"] = lambda *a: policy
        ns["_ceo_thread"] = lambda *a: []
        def reserve(*a): calls["reserve"].append(a); return {"created": True, "command_id": "READ-1"}
        def read(*a, **k):
            calls["read"].append(a)
            return [{"success": True, "result": {"summary": "Freshly read Admin source."}}], "Freshly read Admin source."
        def queue(*a): calls["queue"].append(dict(a[-1])); return {"created": True, "outbox_id": "OUT-1", "command_id": "NOTIFY-1"}
        def complete(*a): calls["complete"].append(a)
        def reconcile(*a):
            calls["reconcile"].append(a)
            return snapshot["portfolio"], {"success": True, "counts": {}, "private_read_count": 0}
        ns.update({"_ceo_reserve": reserve, "_ceo_read": read, "_ceo_queue": queue,
            "_ceo_complete_read": complete, "_ceo_reconcile_portfolio": reconcile})
        store = types.SimpleNamespace(verify_ceo_private_read=lambda *a, **k: {"allowed": True})
        with self.fake_modules(store=store):
            result = ns["run_ceo_work"](self.lease, policy, guard=Guard(), sweep_due=refreshed)
        return result, calls

    def test_no_sweep_cadence_never_reports_retained_verification_as_current(self):
        moment = datetime(2026, 12, 21, 5, 5, tzinfo=timezone.utc)
        policy = {"policy_id": "POLICY-2", "scope_sha256": "s"*64,
            "scope": {"binding_id": "OWNER-1", "allowed_goal_ids": ["GOAL-1"],
                "allowed_capabilities": ["read_email_admin"], "allowed_resource_ids": ["gmail_mailbox:charlnieuwendyk@gmail.com"]},
            "activated_at": (moment-timedelta(days=1)).isoformat()}
        current = {**self.goal, "title": "Current approved responsibility", "objective": "Changed current objective"}
        for changed in ("charter", "policy", "scope", "removed_goal", "same_source_cache", "future_as_of", "missing_as_of"):
            with self.subTest(changed=changed):
                cached = {"policy_id": policy["policy_id"], "scope_sha256": policy["scope_sha256"],
                    "goal_source_sha256": "g"*64, "scope_complete": True,
                    "observed_at": (moment-timedelta(minutes=10)).isoformat(),
                    "goals": [{"goal_id": "GOAL-1", "title": "Old verified responsibility", "status": "verified_outcome",
                        "current_evidence": [{"summary": "Old source says everything is complete."}]}]}
                if changed == "charter": cached["goal_source_sha256"] = "old-charter"
                if changed == "policy": cached["policy_id"] = "OLD-POLICY"
                if changed == "scope": cached["scope_sha256"] = "old-scope"
                if changed == "removed_goal": cached["goals"][0]["goal_id"] = "OLD-GOAL"
                if changed == "same_source_cache": cached["observed_at"] = moment.isoformat()
                if changed == "future_as_of": cached["observed_at"] = (moment+timedelta(days=1)).isoformat()
                if changed == "missing_as_of": cached.pop("observed_at")
                retained = json.dumps(cached, sort_keys=True)
                snapshot = {"thread_id": "THREAD-1", "chat_id": "123", "scheduled": [], "legacy_count": 0,
                    "observed_at": moment, "goals": [current], "goal_source_sha256": "g"*64,
                    "commitments": [], "portfolio": cached}
                result, calls = self._cadence_message_harness(snapshot, policy)
                self.assertTrue(result["success"], result)
                self.assertEqual(len(calls["queue"]), 1); self.assertEqual(len(calls["reconcile"]), 0)
                message = calls["queue"][0]["private_text"]
                self.assertIn("Current approved responsibility", message)
                self.assertNotIn("Old verified responsibility", message)
                self.assertNotIn("Old source says", message); self.assertNotIn("verified outcome", message)
                self.assertIn("not yet verified", message)
                self.assertIn("Freshly read Admin source.", message)
                if changed not in {"future_as_of", "missing_as_of"}:
                    self.assertIn("as of " + cached["observed_at"], message)
                else:
                    self.assertIn("Portfolio timing is not verified", message)
                self.assertEqual(json.dumps(cached, sort_keys=True), retained)
                self.assertFalse(result["sweep_completed"])

    def test_same_cycle_matching_portfolio_can_render_current_verification(self):
        moment = datetime(2026, 12, 21, 5, 5, tzinfo=timezone.utc)
        policy = {"policy_id": "POLICY-1", "scope_sha256": "s"*64,
            "scope": {"binding_id": "OWNER-1", "allowed_goal_ids": ["GOAL-1"],
                "allowed_capabilities": ["read_email_admin"], "allowed_resource_ids": ["gmail_mailbox:charlnieuwendyk@gmail.com"]},
            "activated_at": (moment-timedelta(days=1)).isoformat()}
        portfolio = {"policy_id": policy["policy_id"], "scope_sha256": policy["scope_sha256"],
            "goal_source_sha256": "g"*64, "scope_complete": True, "observed_at": moment.isoformat(),
            "goals": [{"goal_id": "GOAL-1", "title": self.goal["title"], "status": "verified_outcome", "current_evidence": []}]}
        snapshot = {"thread_id": "THREAD-1", "chat_id": "123", "scheduled": [], "legacy_count": 0,
            "observed_at": moment, "goals": [self.goal], "goal_source_sha256": "g"*64,
            "commitments": [], "portfolio": portfolio}
        result, calls = self._cadence_message_harness(snapshot, policy, refreshed=True)
        self.assertTrue(result["success"], result); self.assertEqual(len(calls["reconcile"]), 1)
        self.assertEqual(len(calls["queue"]), 1)
        message = calls["queue"][0]["private_text"]
        self.assertIn("Portfolio reviewed as of " + moment.isoformat(), message)
        self.assertIn("Operational CEO: verified outcome", message)
        self.assertNotIn("Retained portfolio review", message)

    def test_conclusive_domain_outage_retries_on_next_natural_pass(self):
        ns = self.briefing(); saved = []
        goal = {**self.goal, "business_area": "orders"}
        policy = {"policy_id": "POLICY-1", "scope_sha256": "s"*64, "scope": {"binding_id": "OWNER-1", "allowed_goal_ids": ["GOAL-1"], "allowed_capabilities": ["read_orders_status"], "allowed_resource_ids": ["orders:portfolio"]}, "activated_at": self.now.isoformat()}
        snapshot = {"thread_id": "THREAD-1", "chat_id": "123", "scheduled": [], "legacy_count": 0, "observed_at": self.now,
            "commitments": [], "goals": [goal], "goal_source_sha256": "g"*64}
        states = iter(("source_unavailable", "observed"))
        ns["_ceo_goal_observation"] = lambda *a: ({"goal_id": "GOAL-1", "source_type": "goal_domain_read", "status": next(states)}, 1)
        ns["_ceo_save_portfolio"] = lambda *a: saved.append(a[4])
        def reconcile(*a, **k): return {"success": True, "scope_complete": True, "work": [], "counts": {}, "continuation": None}
        with self.fake_modules(reconcile=reconcile):
            first, _ = ns["_ceo_reconcile_portfolio"](None, self.lease, policy, snapshot, Guard(), {})
            self.assertFalse(first["scope_complete"]); self.assertIsNone(first["goal_after_id"])
            snapshot["portfolio"] = first
            final, _ = ns["_ceo_reconcile_portfolio"](None, self.lease, policy, snapshot, Guard(), {})
        self.assertTrue(final["scope_complete"])
        self.assertEqual(final["work"][0]["status"], "observed")

    def test_read_transport_unknown_never_composes_or_queues_a_report(self):
        ns = self.briefing()
        ns["run_executive_plan"] = lambda *a, **k: [{"success": False, "result": {"reconciliation_required": True}}]
        ns["compose_executive_reply"] = lambda *a, **k: self.fail("composeafterunknown")
        with self.assertRaisesRegex(ValueError, "transport_reconciliation_required"):
            ns["_ceo_read"](None, self.lease, {}, "COMMAND-1", "read_orders_status", "orders:portfolio", "a"*64, Guard(), {}, policy_contract={"scope": {}})

    def test_sam_followup_admission_discloses_retained_only_and_rejects_fresh_before_qualification(self):
        class Store:
            def __init__(self): self.qualified = 0; self.saved = []
            def record_message(self, *a, **k): return {"message_id": "MSG-" + "A"*20}, 200
            def recent_context(self, *a): return {"success": True, "open_context": {}}, 200
            def record_intent(self, *a): return {"intent_id": "INTENT-" + "B"*20}, 200
            def qualify_private_scheduled_read(self, *a, **k):
                self.qualified += 1
                return {"allowed": True, "binding_id": "OWNER-1", "goal_id": "GOAL-1", "policy_id": "POLICY-1", "scope_hash": "a"*64}, 200
            def update_thread_context(self, *a, **k): self.saved.append(k["append_scheduled_read"]); return {"success": True}, 200
            def record_tool_execution(self, *a, **k): pass
        for fresh in (False, True):
            store = Store(); request = "show latest SAM conversation 123" if fresh else "show SAM conversation 123"
            ns = {"datetime": datetime, "timedelta": timedelta, "timezone": timezone, "normalize_private_media": lambda p: [],
                "build_schedulable_read": self.exec["build_schedulable_read"], "stable_id": lambda *a: "FOLLOWUP-1",
                "authority_for_intent": lambda *a, **k: {"allowed": True, "tier": "auto"},
                "_reply": lambda b, text, *a, **k: ({"summary": text}, 200)}
            ns["plan_owner_intent"] = lambda text, context, **kwargs: ({"type": "schedule_follow_up", "confidence": 1,
                "args": {"request": request, "delay_minutes": 1}, "explicit_owner_command": True}
                if text == "check later" else {"type": "read_sam_conversation", "confidence": 1, "args": {"conversation_id": "123"}})
            functions("private_runtime", ns)
            result, _ = ns["_handle_message"]({"update_id": 1, "message": {"text": "check later"}}, {"binding_id": "OWNER-1", "thread_id": "THREAD-1"}, store, None, {"CHARLIE_CEO_WORKER_ENABLED": "1"})
            self.assertEqual(store.qualified, int(not fresh)); self.assertEqual(len(store.saved), int(not fresh))
            self.assertIn("retained", result["summary"])
            if fresh: self.assertNotIn("I will check", result["summary"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
