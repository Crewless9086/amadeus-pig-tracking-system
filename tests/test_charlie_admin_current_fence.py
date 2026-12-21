"""Finite pure tests for Admin03 acquisition and final DB-time boundaries.

The transactional DB below is synthetic. It asserts the selected SQL predicate,
models current-row/DB-time expiry and rollback, and does not qualify PostgreSQL.
"""
import copy
import hashlib
import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

from modules.charlie import admin_work as work, executive_store as store, email_store

BINDING = "OWNER-FIXTURE"
AWI = "AWI-1234567890ABCDEF1234"
COMMAND = "CMD-" + "A" * 20
RUN = "CLAIM-" + "b" * 32
LEASE = {"binding_id": BINDING, "service_id": "srv-fixture", "source_revision": "a" * 40,
    "instance_id": "srv-fixture-instance", "process_nonce": "11111111-1111-4111-8111-111111111111",
    "lease_id": "22222222-2222-4222-8222-222222222222", "generation": 3,
    "policy_scope_sha256": "b" * 64}
FENCE_PARTS = (
    "exists (", "app_private.charlie_executive_worker_state s", "s.worker_key='charlie-ceo-v1'",
    "s.binding_id=%(binding_id)s", "s.enabled", "s.activated_at <= clock_timestamp()",
    "s.expected_service_id=%(service_id)s", "s.expected_source_revision=%(source_revision)s",
    "s.lease_id=%(lease_id)s::uuid", "s.generation=%(generation)s",
    "s.owner_instance_id=%(instance_id)s", "s.owner_process_nonce=%(process_nonce)s::uuid",
    "s.policy_scope_sha256=%(policy_scope_sha256)s", "b.status='active'", "p.enabled",
    "p.expires_at > clock_timestamp()", "s.cycle_deadline_at > clock_timestamp()",
    "s.lease_until > clock_timestamp()", "returning")


def task():
    return {"version": "charlie_admin_task_v1", "type": "github_pr_scope_read", "binding_id": BINDING,
        "policy_id": "POLICY-fixture", "goal_id": "GOAL-fixture", "capability": "github_pr_scope_read",
        "resource_id": work.ADMIN_TASK_RESOURCE, "effect": "read_only",
        "arguments": {"repository": work.ADMIN_TASK_REPOSITORY, "pull_request_number": 1524}}


def read_result():
    return {"success": True, "read_completed": True, "capability": work.ADMIN_TASK_CAPABILITY,
        "review_target": task()["arguments"], "write_authority": False, "confidence": .99,
        "sources": [{"name": "fixture"}], "freshness": {"mode": "fixture"},
        "agent": {"agent_id": work.ADMIN_TASK_AGENT, "run_id": "ARUN-fixture", "evidence_sufficient": True}}


class Model:
    def __init__(self, case, operation):
        self.case, self.operation = case, operation
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        descriptor = task()
        self.row = [AWI, BINDING, "Read", "", "open", work.ADMIN_TASK_AGENT, "Read", None,
            now, now, {}, {"admin_task": descriptor, "admin_task_sha256": work.admin_task_sha256(descriptor)}, None]
        self.commands = {}
        if operation != "claim":
            self.row[4], self.row[12] = "in_progress", RUN
            self.row[11]["admin_task_command_id"] = COMMAND
            self.commands[COMMAND] = {"status": "authorized"}
        self.clock, self.deadline, self.lease_until = 0, 3, 4
        self.current_lease, self.enabled, self.active_owner, self.policy_enabled = copy.deepcopy(LEASE), True, True, True
        self.queries, self.events = [], []
        self.guard_count = self.transaction_count = self.rollback_count = self.commit_count = 0
        self.mutations = 0
        self.after_verify = self.after_dml = None
        self.active_transaction = False
        self.value = None

    def fresh(self, lease):
        return (self.clock < self.deadline and self.clock < self.lease_until and self.enabled
            and self.active_owner and self.policy_enabled and lease == self.current_lease)

    def guard(self, cursor, lease):
        self.case.assertIs(cursor, self)
        self.case.assertTrue(self.active_transaction)
        self.guard_count += 1
        self.events.append("GUARD")
        if not self.fresh(lease):
            raise ValueError("ceo_lease_lost")

    @contextmanager
    def transaction(self, **kwargs):
        self.case.assertIs(kwargs["read_only"], False)
        self.transaction_count += 1
        self.active_transaction = True
        snapshot = copy.deepcopy((self.row, self.commands))
        try:
            yield self
        except BaseException:
            self.rollback_count += 1
            self.row, self.commands = snapshot
            raise
        else:
            self.commit_count += 1
        finally:
            self.active_transaction = False

    def execute(self, query, params):
        self.queries.append((query, params))
        if query.startswith("select"):
            self.events.append("AWI_LOCK")
            self.value = tuple(copy.deepcopy(self.row))
            return
        self.case.assertTrue(query.startswith("update"))
        self.events.append("DML")
        for fragment in FENCE_PARTS:
            self.case.assertIn(fragment, query)
        actual = {key: params[key] for key in LEASE}
        self.case.assertEqual(actual, LEASE)
        self.value = None
        if not self.fresh(actual):
            return
        self.mutations += 1
        if query.startswith("update public.charlie_control_commands"):
            self.commands[COMMAND] = {"status": "blocked" if self.operation == "recover" else params["state"]}
            self.value = (COMMAND,)
        else:
            if self.operation == "claim":
                self.row[4], self.row[12] = "in_progress", params["run"]
            elif self.operation == "finish":
                self.row[4], self.row[10] = params["status"], json.loads(params["result"])
            else:
                self.row[4] = "waiting_external"
            self.row[11] = json.loads(params["evidence"])
            self.value = tuple(copy.deepcopy(self.row))
        if self.after_dml:
            self.after_dml(self)

    def fetchone(self):
        return self.value

    def authorize(self, cursor, lease, **kwargs):
        self.case.assertIs(cursor, self)
        self.commands[COMMAND] = {"status": "authorized"}
        run = "CLAIM-" + hashlib.sha256(("ceo-admin-run:" + kwargs["idempotency_key"]).encode()).hexdigest()[:32]
        if self.after_verify:
            self.after_verify(self)
        return {"allowed": True, "created": True, "command_id": COMMAND, "claim_run_id": run,
                "policy_id": task()["policy_id"]}

    def verify(self, cursor, lease, command):
        self.case.assertIs(cursor, self)
        self.case.assertEqual(command, COMMAND)
        if self.after_verify:
            self.after_verify(self)
        return {"allowed": True}

    def reconciliation(self, cursor, lease, command):
        self.verify(cursor, lease, command)
        return {"allowed": True, "work_item_id": AWI, "command_id": COMMAND, "claim_run_id": RUN,
            "disposition": "hold_outcome_unknown_only", "interrupted_event_id": "EVENT-fixture"}


class CurrentFenceTests(unittest.TestCase):
    def run_operation(self, model, lease=LEASE):
        with patch.object(email_store, "transaction", side_effect=model.transaction), \
             patch.object(store, "_ceo_command_guard", side_effect=model.guard), \
             patch.object(store, "authorize_and_record_ceo_admin_command", side_effect=model.authorize), \
             patch.object(store, "verify_ceo_admin_command", side_effect=model.verify), \
             patch.object(store, "verify_ceo_admin_reconciliation", side_effect=model.reconciliation):
            if model.operation == "claim":
                return work.claim_typed_worker_run(BINDING, AWI, worker_lease=lease,
                    expected_version=work.work_version(work._item(model.row)))
            if model.operation == "finish":
                return work.record_typed_worker_result(BINDING, AWI, worker_lease=lease,
                    command_id=COMMAND, expected_run_id=RUN, result=read_result())
            return work.reconcile_interrupted_admin_task(BINDING, AWI, worker_lease=lease,
                expected_version=work.work_version(work._item(model.row)))

    def test_exact_pure_lease_and_binding_refuse_before_transaction_or_credential(self):
        self.assertTrue(store._ceo_lease(LEASE))
        invalid = (None, {}, {"binding_id": BINDING}, {**LEASE, "generation": True},
            {**LEASE, "lease_id": "not-uuid"}, {**LEASE, "unexpected": "x"},
            {**LEASE, "binding_id": "OWNER-OTHER"})
        for operation in ("claim", "finish", "recover"):
            for lease in invalid:
                with self.subTest(operation=operation, lease=lease):
                    model = Model(self, operation)
                    with patch.object(work, "_database_url") as getter, patch.object(work, "_connect") as connect:
                        result, code = self.run_operation(model, lease)
                    self.assertEqual(code, 403)
                    self.assertFalse(result["success"])
                    self.assertEqual(model.transaction_count, 0)
                    getter.assert_not_called(); connect.assert_not_called()

    def test_time_crossing_after_verification_before_first_dml_rolls_back_authorization(self):
        for operation in ("claim", "finish", "recover"):
            with self.subTest(operation=operation):
                model = Model(self, operation)
                before = copy.deepcopy((model.row, model.commands))
                model.after_verify = lambda db: setattr(db, "clock", db.deadline)
                result, code = self.run_operation(model)
                self.assertEqual(code, 503); self.assertFalse(result["success"])
                self.assertEqual(model.mutations, 0)
                self.assertEqual((model.row, model.commands), before)
                self.assertEqual((model.commit_count, model.rollback_count), (0, 1))

    def test_expiry_between_paired_mutations_rolls_back_command_and_work(self):
        for operation in ("finish", "recover"):
            with self.subTest(operation=operation):
                model = Model(self, operation)
                before = copy.deepcopy((model.row, model.commands))
                model.after_dml = lambda db: setattr(db, "clock", db.deadline)
                result, code = self.run_operation(model)
                self.assertEqual(code, 503); self.assertFalse(result["success"])
                self.assertEqual(model.mutations, 1)
                self.assertEqual((model.row, model.commands), before)
                self.assertEqual((model.commit_count, model.rollback_count), (0, 1))

    def test_final_guard_rolls_back_deadline_revocation_and_supersession_after_last_write(self):
        for operation, writes in (("claim", 1), ("finish", 2), ("recover", 2)):
            for change in ("deadline", "lease_expiry", "disabled", "policy_revoked", "superseded"):
                with self.subTest(operation=operation, change=change):
                    model = Model(self, operation)
                    before = copy.deepcopy((model.row, model.commands))
                    def cross(db):
                        if db.mutations != writes: return
                        if change == "deadline": db.clock = db.deadline
                        elif change == "lease_expiry": db.clock = db.lease_until
                        elif change == "disabled": db.enabled = False
                        elif change == "policy_revoked": db.policy_enabled = False
                        else: db.current_lease["generation"] += 1
                    model.after_dml = cross
                    result, code = self.run_operation(model)
                    self.assertEqual(code, 503); self.assertFalse(result["success"])
                    self.assertEqual(model.guard_count, 2)
                    self.assertEqual((model.row, model.commands), before)
                    self.assertEqual((model.commit_count, model.rollback_count), (0, 1))

    def test_positive_current_transaction_has_fresh_fence_for_all_five_statements_and_final_guard(self):
        for operation, writes, status in (("claim", 1, "in_progress"), ("finish", 2, "done"),
                                           ("recover", 2, "waiting_external")):
            with self.subTest(operation=operation):
                model = Model(self, operation)
                result, code = self.run_operation(model)
                self.assertEqual(code, 200); self.assertTrue(result["success"])
                self.assertEqual(model.row[4], status)
                self.assertEqual(model.mutations, writes)
                self.assertEqual(model.events[0:2], ["GUARD", "AWI_LOCK"])
                self.assertEqual(model.events[-1], "GUARD")
                self.assertEqual((model.commit_count, model.rollback_count), (1, 0))
                if operation != "claim":
                    self.assertFalse(result["business_completed"])
                    self.assertFalse(result["delivery_confirmed"])

    def test_readonly_reconciliation_success_also_requires_fresh_final_guard(self):
        for disposition in ("already_recorded_read_only", "held_outcome_unknown"):
            with self.subTest(disposition=disposition):
                model = Model(self, "recover")
                if disposition == "already_recorded_read_only":
                    model.row[4] = "done"
                    model.row[11].update(read_completed=True, business_completed=False, delivery_confirmed=False)
                else:
                    model.row[4] = "waiting_external"
                    model.row[11]["admin_task_recovery"] = {"state": "outcome_unknown"}
                before = copy.deepcopy(model.row)
                def verify(cursor, lease, command):
                    model.clock = model.deadline
                    return {"allowed": True, "work_item_id": AWI, "command_id": COMMAND,
                        "claim_run_id": RUN, "disposition": disposition}
                with patch.object(email_store, "transaction", side_effect=model.transaction), \
                     patch.object(store, "_ceo_command_guard", side_effect=model.guard), \
                     patch.object(store, "verify_ceo_admin_reconciliation", side_effect=verify):
                    result, code = work.reconcile_interrupted_admin_task(BINDING, AWI, worker_lease=LEASE,
                        expected_version=work.work_version(work._item(model.row)))
                self.assertEqual(code, 503); self.assertFalse(result["success"])
                self.assertEqual(model.row, before)
                self.assertEqual(model.mutations, 0)
                self.assertEqual(model.guard_count, 2)


if __name__ == "__main__":
    unittest.main()
