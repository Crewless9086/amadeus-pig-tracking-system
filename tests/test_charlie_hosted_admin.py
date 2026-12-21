"""Focused source-only selector tests; actual SQL/concurrency is not qualified."""
import copy
import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from modules.charlie import admin_work as admin, executive_store as store, email_store, private_tools
from modules.charlie.executive_runtime import _run_hosted_ceo_admin

BINDING = "OWNER-FIXTURE"
LEASE = {"binding_id": BINDING, "service_id": "srv-fixture", "source_revision": "a" * 40,
    "instance_id": "srv-fixture-instance", "process_nonce": "11111111-1111-4111-8111-111111111111",
    "lease_id": "22222222-2222-4222-8222-222222222222", "generation": 3,
    "policy_scope_sha256": ""}
SCOPE = {"version": "charlie_ceo_scope_v1", "binding_id": BINDING,
    "allowed_capabilities": ["charlie.ceo.worker", "github_pr_scope_read"],
    "allowed_resource_ids": [admin.ADMIN_TASK_RESOURCE], "allowed_goal_ids": ["GOAL-fixture"]}
LEASE["policy_scope_sha256"] = store._ceo_scope(SCOPE, BINDING)
POLICY = {"policy_id": "POLICY-fixture", "scope": SCOPE, "scope_sha256": LEASE["policy_scope_sha256"]}


def row(status="open"):
    descriptor = {"version": "charlie_admin_task_v1", "type": "github_pr_scope_read", "binding_id": BINDING,
        "policy_id": POLICY["policy_id"], "goal_id": "GOAL-fixture", "capability": "github_pr_scope_read",
        "resource_id": admin.ADMIN_TASK_RESOURCE, "effect": "read_only",
        "arguments": {"repository": admin.ADMIN_TASK_REPOSITORY, "pull_request_number": 1524}}
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    return ["AWI-" + "A" * 20, BINDING, "Read", "", status, admin.ADMIN_TASK_AGENT, "Read", None,
        now, now, {}, {"admin_task": descriptor, "admin_task_sha256": admin.admin_task_sha256(descriptor)}, None]


class HostedAdminTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.selected = row()
        self.queries = []
        self.remaining = [90, 90]
        self.guard_result = True
        self.guard = SimpleNamespace(remaining_seconds=self.seconds)
        # A callable object preserves the actual __call__/remaining_seconds ABI.
        owner = self
        class Guard:
            def __call__(self): owner.events.append("GUARD"); return owner.guard_result
            def remaining_seconds(self): return owner.seconds()
        self.guard = Guard()
        @contextmanager
        def transaction(**kwargs):
            self.assertIs(kwargs["read_only"], False)
            self.events.append("SELECT_TRANSACTION")
            yield SimpleNamespace(execute=self.execute, fetchone=lambda: self.selected)
            self.events.append("SELECT_COMMIT")
        def current(cursor, lease):
            self.assertEqual(lease, LEASE)
            self.events.append("DB_GUARD")
            return POLICY
        self.stack = []
        for module, name, value in ((email_store, "transaction", transaction),
                (store, "_ceo_command_guard", current), (admin, "reconcile_interrupted_admin_task", self.reconcile),
                (private_tools, "execute_admin_task", self.execute_task)):
            patcher = patch.object(module, name, side_effect=value)
            self.stack.append(patcher.start()); self.addCleanup(patcher.stop)
        self.execute_result = ({"success": True, "status": "admin_task_read_completed", "business_completed": False}, 200)
        self.reconcile_result = ({"success": True, "status": "admin_task_outcome_unknown_held", "retry_permitted": False}, 200)

    def seconds(self):
        return self.remaining.pop(0) if len(self.remaining) > 1 else self.remaining[0]

    def execute(self, query, params):
        self.events.append("SELECT")
        self.queries.append((query, params))

    def execute_task(self, binding, awi, **kwargs):
        self.assertIn("SELECT_COMMIT", self.events)
        self.assertEqual(binding, BINDING)
        self.assertEqual(kwargs["worker_lease"], LEASE)
        self.assertIs(kwargs["guard"], self.guard)
        self.assertEqual(kwargs["expected_version"], admin.work_version(admin._item(self.selected)))
        self.events.append("EXECUTE_TYPED")
        return self.execute_result

    def reconcile(self, binding, awi, **kwargs):
        self.assertIn("SELECT_COMMIT", self.events)
        self.assertEqual(binding, BINDING)
        self.assertEqual(kwargs["expected_version"], admin.work_version(admin._item(self.selected)))
        self.events.append("HOLD_RECONCILE")
        return self.reconcile_result

    def run_selector(self, **kwargs):
        return _run_hosted_ceo_admin(kwargs.get("lease", LEASE), kwargs.get("policy", POLICY),
            guard=kwargs.get("guard", self.guard), db=kwargs.get("db"))

    def test_default_malformed_and_unscoped_refuse_before_transaction(self):
        for values in ({"lease": None}, {"lease": {"lease_id": "truthy"}}, {"guard": None},
                {"policy": {**POLICY, "scope_sha256": "0" * 64}},
                {"policy": {**POLICY, "scope": {**SCOPE, "binding_id": "OWNER-OTHER"}}}):
            with self.subTest(values=values):
                result = self.run_selector(**values)
                self.assertEqual(result["blocked_count"], 1)
                self.assertNotIn("SELECT_TRANSACTION", self.events)
        self.assertEqual(self.queries, [])

    def test_one_open_typed_read_commits_selector_before_existing_executor(self):
        result = self.run_selector()
        self.assertEqual(result["processed_count"], 1)
        self.assertEqual(self.events.count("EXECUTE_TYPED"), 1)


        query, params = self.queries[0]
        for fragment in ("w.status='open'", "w.status='in_progress'", "limit 1", "g.status='active'",
                         "charlie_ceo_tick_interrupted", "not (w.evidence ? 'admin_task_recovery')"):
            self.assertIn(fragment, query)
        self.assertNotIn("waiting_external", query)
        self.assertEqual(params["binding"], BINDING)
        self.assertEqual(params["policy"], POLICY["policy_id"])
        self.assertEqual(params["resource"], admin.ADMIN_TASK_RESOURCE)
        self.assertEqual(params["goals"], SCOPE["allowed_goal_ids"])
        self.assertEqual(self.events.count("SELECT"), 1)
        self.assertEqual(set(result), {"processed_count", "deferred_count", "failed_count", "blocked_count", "notification_queued_count"})

    def test_less_than_75_seconds_before_or_after_snapshot_defers_without_dispatch(self):
        for remaining in ([74, 74], [90, 74]):
            with self.subTest(remaining=remaining):
                self.remaining = list(remaining)
                self.events.clear(); self.queries.clear()
                result = self.run_selector()
                self.assertEqual(result["deferred_count"], 1)
                self.assertNotIn("EXECUTE_TYPED", self.events)
                self.assertNotIn("HOLD_RECONCILE", self.events)

    def test_expired_in_progress_only_reconciles_hold_never_executes(self):
        self.selected = row("in_progress")
        result = self.run_selector()
        self.assertEqual(result["blocked_count"], 1)
        self.assertEqual(self.events.count("HOLD_RECONCILE"), 1)
        self.assertNotIn("EXECUTE_TYPED", self.events)

    def test_invalid_target_changed_scope_and_recovery_marker_never_dispatch(self):
        for change in ("boolean_pr", "foreign_policy", "recovery", "waiting_external"):
            with self.subTest(change=change):
                self.selected = row()
                self.remaining = [90, 90]
                self.events.clear()
                if change == "boolean_pr": self.selected[11]["admin_task"]["arguments"]["pull_request_number"] = True
                elif change == "foreign_policy": self.selected[11]["admin_task"]["policy_id"] = "POLICY-other"
                elif change == "recovery": self.selected[11]["admin_task_recovery"] = {"state": "outcome_unknown"}
                else: self.selected[4] = "waiting_external"
                result = self.run_selector()
                self.assertEqual(result["failed_count"], 1)
                self.assertNotIn("EXECUTE_TYPED", self.events)
                self.assertNotIn("HOLD_RECONCILE", self.events)

    def test_no_candidate_lost_guard_and_duplicate_denial_do_not_loop_or_retry(self):
        self.selected = None
        self.assertEqual(sum(self.run_selector().values()), 0)
        self.selected = row(); self.events.clear(); self.guard_result = False
        self.assertEqual(self.run_selector()["blocked_count"], 1)
        self.assertNotIn("EXECUTE_TYPED", self.events)
        self.guard_result = True; self.events.clear()
        self.execute_result = ({"success": False, "status": "admin_task_command_already_recorded"}, 409)
        self.assertEqual(self.run_selector()["blocked_count"], 1)
        self.assertEqual(self.events.count("EXECUTE_TYPED"), 1)


    def test_postinvocation_unknown_is_propagated_without_followon_work_or_fake_completion(self):
        for operation, body, code in (("open", {"success":False}, 503),
                ("open", {"success":False,"reconciliation_required":True}, 409),
                ("in_progress", {"success":False}, 503)):
            with self.subTest(operation=operation, body=body):
                self.selected = row(operation)
                self.remaining = [90,90]; self.events.clear()
                if operation == "open": self.execute_result = (body,code)
                else: self.reconcile_result = (body,code)
                result = self.run_selector()
                self.assertTrue(result["reconciliation_required"])
                self.assertEqual(result["lease"],LEASE)
                self.assertEqual(result["processed_count"],0)
                self.assertEqual(self.events.count("EXECUTE_TYPED")+self.events.count("HOLD_RECONCILE"),1)
        self.selected = row(); self.remaining = [90,90]; self.events.clear()
        self.execute_result = ({"success":True,"status":"admin_task_waiting_external"},200)
        result = self.run_selector()
        self.assertEqual(result["processed_count"],0)
        self.assertNotIn("reconciliation_required",result)


class OwnedAdminEntryTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.remaining = [90, 90]
        self.guard_answers = [True, True]
        owner = self
        class Guard:
            def __call__(self):
                owner.events.append("GUARD")
                return owner.guard_answers.pop(0)
            def remaining_seconds(self): return owner.remaining.pop(0)
        self.guard = Guard()
        self.claimed = {"task": row()[11]["admin_task"], "command_id": "CMD-fixture", "run_claim": "CLAIM-fixture"}
        self.factory = lambda value: None

        def read_current(binding, work_item_id, **kwargs):
            self.events.append("READ_CURRENT")
            self.assertEqual((binding, work_item_id), (BINDING, row()[0]))
            self.assertEqual(kwargs["database_url"], "synthetic")
            self.assertIs(kwargs["connect_factory"], self.factory)
            self.assertIs(kwargs["read_bounded"], True)
            return {"success": True, "work_item": admin._item(row())}, 200
        current_read = patch.object(private_tools, "get_work_item", side_effect=read_current)
        self.current_read = current_read.start()
        self.addCleanup(current_read.stop)

    def invoke(self, **overrides):
        values = {"worker_lease": LEASE, "expected_version": "A" * 12, "guard": self.guard,
                  "database_url": "synthetic", "connect_factory": self.factory}
        values.update(overrides)
        return private_tools.execute_admin_task(BINDING, row()[0], **values)

    def test_default_and_malformed_guard_or_lease_refuse_before_claim_or_provider(self):
        for values in ({"guard": None}, {"guard": object()}, {"worker_lease": None},
                       {"worker_lease": {"binding_id": BINDING}},
                       {"worker_lease": {**LEASE, "binding_id": "OWNER-OTHER"}}):
            with self.subTest(values=values), patch.object(private_tools, "claim_typed_worker_run") as claim, \
                 patch.object(private_tools, "delegate_to_agent") as delegate:
                result, code = self.invoke(**values)
                self.assertEqual(code, 403); self.assertFalse(result["success"])
                claim.assert_not_called(); delegate.assert_not_called()

        self.current_read.assert_not_called()

    def test_positive_claim_guard_delegate_result_forward_same_database(self):
        def claim(*args, **kwargs):
            self.events.append("CLAIM")
            self.assertEqual(kwargs["database_url"], "synthetic")
            self.assertIs(kwargs["connect_factory"], self.factory)
            return self.claimed, 200
        def delegate(*args, **kwargs): self.events.append("DELEGATE"); return {"success": True}, 200
        def save(*args, **kwargs):
            self.events.append("SAVE")
            self.assertEqual(kwargs["database_url"], "synthetic")
            self.assertIs(kwargs["connect_factory"], self.factory)
            return {"success": True, "business_completed": False}, 200
        with patch.object(private_tools, "claim_typed_worker_run", side_effect=claim), \
             patch.object(private_tools, "delegate_to_agent", side_effect=delegate), \
             patch.object(private_tools, "record_typed_worker_result", side_effect=save):
            result, code = self.invoke()
        self.assertEqual(code, 200); self.assertFalse(result["business_completed"])
        self.assertEqual(self.events, ["GUARD", "READ_CURRENT", "CLAIM", "GUARD", "DELEGATE", "SAVE"])

        self.current_read.assert_called_once()

    def test_lost_or_short_postclaim_guard_holds_exact_claim_without_delegate_or_retry(self):
        for after in (False, "short"):
            with self.subTest(after=after):
                self.remaining = [90, 64 if after == "short" else 90]
                self.guard_answers = [True, False]
                with patch.object(private_tools, "claim_typed_worker_run", return_value=(self.claimed, 200)) as claim, \
                     patch.object(private_tools, "delegate_to_agent") as delegate, \
                     patch.object(private_tools, "record_typed_worker_result") as save:
                    result, code = self.invoke()
                self.assertEqual(code, 409)
                self.assertTrue(result["reconciliation_required"]); self.assertFalse(result["retry_permitted"])
                self.assertEqual(result["lease"], LEASE)
                self.assertEqual(result["command_id"], self.claimed["command_id"])
                claim.assert_called_once(); delegate.assert_not_called(); save.assert_not_called()

    def test_duplicate_claim_and_late_result_denial_do_not_forge_completion(self):
        with patch.object(private_tools, "claim_typed_worker_run", return_value=({"success": False}, 409)), \
             patch.object(private_tools, "delegate_to_agent") as delegate:
            result, code = self.invoke()
        self.assertEqual(code, 409); delegate.assert_not_called()
        self.remaining = [90, 90]; self.guard_answers = [True, True]
        with patch.object(private_tools, "claim_typed_worker_run", return_value=(self.claimed, 200)), \
             patch.object(private_tools, "delegate_to_agent", return_value=({"success": True}, 200)), \
             patch.object(private_tools, "record_typed_worker_result", return_value=({"success": False}, 503)) as save:
            result, code = self.invoke()
        self.assertEqual(code, 503); self.assertFalse(result["success"])
        save.assert_called_once()
