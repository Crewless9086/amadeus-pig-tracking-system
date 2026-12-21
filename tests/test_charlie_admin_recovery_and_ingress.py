import copy
import json
import unittest
from unittest.mock import patch
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

from modules.charlie import admin_work as work, executive_store, private_planner as planner, private_tools as tools, email_store
from tests.test_charlie_admin_typed_tasks import BINDING, AWI, LEASE, descriptor, MemoryCursor, MemoryConnection, synthetic_result

COMMAND = "CMD-" + "A" * 20
RUN = "CLAIM-" + "b" * 32


class RecoveryCursor(MemoryCursor):
    def execute(self, query, params):
        if query.startswith("update public.charlie_admin_work_items set status='waiting_external'"):
            self.queries.append((query, params))
            self.row[4] = "waiting_external"
            self.row[11] = json.loads(params["evidence"])
            self.value = tuple(self.row)
        else:
            super().execute(query, params)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.cursor = RecoveryCursor()
        self.cursor.row[4], self.cursor.row[12] = "in_progress", RUN
        self.cursor.row[11]["admin_task_command_id"] = COMMAND
        self.db = {"database_url": "synthetic", "connect_factory": lambda _: MemoryConnection(self.cursor)}
        @contextmanager
        def transaction(**kwargs):
            self.assertIs(kwargs["read_only"], False)
            self.cursor.queries.append(("QUALIFIED_TRANSACTION", {"read_only": False}))
            with MemoryConnection(self.cursor):
                yield self.cursor
        patcher = patch.object(email_store, "transaction", side_effect=transaction)
        patcher.start(); self.addCleanup(patcher.stop)
        def guard(cursor, lease):
            self.assertIs(cursor, self.cursor)
            self.assertIs(lease, LEASE)
            cursor.queries.append(("CURRENT_CEO_GUARD", {}))
        patcher = patch.object(executive_store, "_ceo_command_guard", side_effect=guard, create=True)
        patcher.start(); self.addCleanup(patcher.stop)

    def proof(self, disposition="hold_outcome_unknown_only"):
        return {"allowed": True, "work_item_id": AWI, "command_id": COMMAND,
                "claim_run_id": RUN, "disposition": disposition, "interrupted_event_id": "EVENT-fixture"}

    def reconcile(self, **kwargs):
        values = {"worker_lease": LEASE, "expected_version": work.work_version(work._item(self.cursor.row)), **self.db}
        values.update(kwargs)
        return work.reconcile_interrupted_admin_task(BINDING, AWI, **values)

    def test_process_death_is_held_without_completed_or_retry_claim(self):
        with patch.object(executive_store, "verify_ceo_admin_reconciliation", return_value=self.proof(), create=True):
            result, code = self.reconcile()
        self.assertEqual(code, 200)
        self.assertEqual(self.cursor.row[4], "waiting_external")
        self.assertEqual(self.cursor.row[11]["admin_task_recovery"]["state"], "outcome_unknown")
        self.assertFalse(result["retry_permitted"])
        self.assertFalse(result["business_completed"])
        self.assertEqual(self.cursor.queries[0][0], "QUALIFIED_TRANSACTION")
        self.assertEqual(self.cursor.queries[1][0], "CURRENT_CEO_GUARD")
        self.assertIn("for update", self.cursor.queries[2][0])
        self.assertTrue(all("completed_at=null" in q for q, _ in self.cursor.queries if q.startswith("update")))
        with patch.object(executive_store, "authorize_and_record_ceo_admin_command", create=True) as authorize:
            _, code = work.claim_typed_worker_run(BINDING, AWI, worker_lease=LEASE,
                expected_version=work.work_version(work._item(self.cursor.row)), **self.db)
        self.assertEqual(code, 409); authorize.assert_not_called()

    def test_result_before_save_is_not_promoted_and_late_owner_cannot_finish(self):
        self.cursor.row[10] = synthetic_result()  # A packet alone is not a committed outcome.
        with patch.object(executive_store, "verify_ceo_admin_reconciliation", return_value=self.proof(), create=True):
            result, _ = self.reconcile()
        self.assertFalse(result["business_completed"])
        self.assertFalse(self.cursor.row[11]["read_completed"])
        with patch.object(executive_store, "verify_ceo_admin_command", create=True) as verify:
            _, code = work.record_typed_worker_result(BINDING, AWI, worker_lease=LEASE,
                command_id=COMMAND, expected_run_id=RUN, result=synthetic_result(), **self.db)
        self.assertEqual(code, 409); verify.assert_not_called()

    def test_unknown_finish_commit_reconciles_existing_result_without_write_or_retime(self):
        self.cursor.row[4] = "done"
        self.cursor.row[10] = synthetic_result()
        self.cursor.row[11].update(read_completed=True, business_completed=False, delivery_confirmed=False)
        before = copy.deepcopy(self.cursor.row)
        with patch.object(executive_store, "verify_ceo_admin_reconciliation",
                          return_value=self.proof("already_recorded_read_only"), create=True):
            result, code = self.reconcile()
        self.assertEqual(code, 200)
        self.assertTrue(result["historical_result"])
        self.assertEqual(self.cursor.row, before)
        self.assertFalse(any(q.startswith("update") for q, _ in self.cursor.queries))

    def test_expired_current_owner_or_unproved_old_expiry_cannot_hold(self):
        for checked in ({"allowed": False}, {**self.proof(), "interrupted_event_id": None},
                        {**self.proof(), "work_item_id": "AWI-" + "F" * 20}):
            with self.subTest(checked=checked), patch.object(executive_store,
                    "verify_ceo_admin_reconciliation", return_value=checked, create=True):
                _, code = self.reconcile()
            self.assertIn(code, (403, 409))
            self.assertEqual(self.cursor.row[4], "in_progress")
            self.assertFalse(any(q.startswith("update") for q, _ in self.cursor.queries))

    def test_held_replay_is_read_only_and_none_refuses_before_db(self):
        with patch.object(executive_store, "verify_ceo_admin_reconciliation", return_value=self.proof(), create=True):
            self.reconcile()
        self.cursor.queries.clear()
        with patch.object(executive_store, "verify_ceo_admin_reconciliation",
                          return_value=self.proof("held_outcome_unknown"), create=True):
            result, code = self.reconcile()
        self.assertEqual(code, 200); self.assertFalse(result["retry_permitted"])
        self.assertFalse(any(q.startswith("update") for q, _ in self.cursor.queries))
        with patch.object(work, "_connect", side_effect=AssertionError("no DB")):
            _, code = self.reconcile(worker_lease=None)
        self.assertEqual(code, 403)


class TypedIngressTests(unittest.TestCase):
    ENV = {"CHARLIE_LLM_ENABLED": "1", "CHARLIE_LLM_MODEL": "fixture", "OPENAI_API_KEY": "synthetic"}

    def proposal(self, **updates):
        value = {"type": "create_admin_work_item", "confidence": .99, "risk_flags": [],
            "explicit_owner_command": True, "args": {"worker_type": "github_pr_scope_read",
                "repository": work.ADMIN_TASK_REPOSITORY, "pull_request_number": 1524},
            "administrative_meaning": {"speech_act": "request", "polarity": "affirmative",
                "conditional": False, "desired_state": "create"}}
        value.update(updates)
        return value

    def classify(self, text, proposal):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): return json.dumps({"choices": [{"message": {"content": json.dumps(proposal)}}]}).encode()
        with patch.object(planner, "budgeted_urlopen", return_value=Response()) as budget:
            result = planner.plan_owner_intent(text, environ=self.ENV)
        self.assertEqual(budget.call_count, 1)
        self.assertEqual(budget.call_args.kwargs["purpose"], "charlie_private_plan")
        prompt = json.loads(json.loads(budget.call_args.args[0].data)["messages"][-1]["content"])
        self.assertIn("typed_readonly_review", prompt["administrative_output_contract"])
        return result

    def test_natural_requests_use_semantics_and_closed_source_target(self):
        for text in ("Could you have a look at PR #1524?", "Kan jy asseblief na PR #1524 kyk?",
                     "Read the metadata and file changes for PR #1524."):
            with self.subTest(text=text):
                value = self.classify(text, self.proposal())
                self.assertEqual(value["type"], "create_admin_work_item")
                self.assertTrue(value["explicit_owner_command"])
                self.assertEqual(value["args"]["pull_request_number"], 1524)
                self.assertNotIn("policy_id", value["args"])
                self.assertNotIn("goal_id", value["args"])

    def test_uncertain_model_invented_scope_and_conflicting_source_never_create(self):
        for changes in ({"confidence": .95}, {"explicit_owner_command": False}, {"risk_flags": ["public_post"]},
                        {"args": {**self.proposal()["args"], "policy_id": "invented"}},
                        {"args": {**self.proposal()["args"], "pull_request_number": True}}):
            with self.subTest(changes=changes):
                self.assertEqual(self.classify("Read PR #1524", self.proposal(**changes))["type"], "clarify")
        for text in ("Do not read PR #1524", "Read PR #1524 if ready", "Is PR #1524 done?",
                     "PR #1524 looks good", "Read PR #1524 and PR #1525", "Read another/repository#1524",
                     "Read PR #1524 then deploy it", "Read PR #1524x"):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text, self.proposal())["type"], "clarify")
        with patch.object(planner, "budgeted_urlopen", side_effect=OSError("synthetic")):
            self.assertEqual(planner.plan_owner_intent("Read PR #1524", environ=self.ENV)["type"], "clarify")
        self.assertEqual(planner.plan_owner_intent("Read PR #1524", environ={})["type"], "clarify")

    def test_legacy1498_semantic_route_remains_and_producer_uses_actual_bound_scope(self):
        legacy = self.proposal(args={"worker_type": "release_pr_scope_review"})
        result = self.classify("Please review PR #1498", legacy)
        self.assertEqual(result["args"]["worker_type"], "release_pr_scope_review")
        args = self.classify("Read PR #1524", self.proposal())["args"]
        with patch.object(executive_store, "prepare_ceo_admin_task_descriptor",
                          return_value={"allowed": True, "task_descriptor": descriptor()}, create=True) as prepare, \
             patch.object(tools, "create_work_item", return_value=({"success": True}, 201)) as create:
            _, code = tools._admin_work("admin_work_create", args,
                {"binding_id": BINDING, "source_message_id": "MSG-" + "A" * 20})
        self.assertEqual(code, 201)
        self.assertEqual(prepare.call_args.args, (BINDING, "MSG-" + "A" * 20))
        self.assertEqual(set(prepare.call_args.kwargs), {"capability", "resource_id", "arguments"})
        self.assertEqual(create.call_args.kwargs["task_descriptor"], descriptor())
        with patch.object(executive_store, "prepare_ceo_admin_task_descriptor", return_value={"allowed": False}, create=True), \
             patch.object(tools, "create_work_item") as create:
            _, denied = tools._admin_work("admin_work_create", args, {"binding_id": BINDING})
        self.assertEqual(denied, 403); create.assert_not_called()


class BoundedReadTests(unittest.TestCase):
    def test_list_get_use_existing_readonly_cursor_and_public_args_cannot_select_plane(self):
        cursor = MemoryCursor()
        cursor.fetchall = lambda: [tuple(cursor.row)]
        execute = cursor.execute
        cursor.execute = lambda query, params: execute(query.lstrip(), params)
        @contextmanager
        def transaction(**kwargs):
            self.assertIs(kwargs["read_only"], True)
            yield cursor
        with patch.object(email_store, "transaction", side_effect=transaction) as bounded, \
             patch.object(work, "_connect", side_effect=AssertionError("no unbounded connection")):
            result, code = work.list_work_items(BINDING, read_bounded=True)
            self.assertEqual(code, 200); self.assertEqual(len(result["items"]), 1)
            _, code = work.get_work_item(BINDING, AWI, read_bounded=True)
            self.assertEqual(code, 200)
        self.assertEqual(bounded.call_count, 2)
        for context, expected in (({"binding_id": BINDING}, False),
                ({"binding_id": BINDING, "ceo_worker_lease": {"binding_id": BINDING, "lease_id": "fixture"}}, True)):
            with patch.object(tools, "list_work_items", return_value=({"success": True, "summary": "fixture"}, 200)) as read:
                tools._admin_work("admin_work_list", {"read_bounded": True}, context)
            self.assertIs(read.call_args.kwargs["read_bounded"], expected)
        with patch.object(tools, "get_work_item") as read:
            _, code = tools._admin_work("admin_work_read", {"work_item_id": AWI},
                {"binding_id": BINDING, "ceo_worker_lease": None})
        self.assertEqual(code, 403); read.assert_not_called()

    def test_actual_transaction_bootstrap_yields_same_readonly_cursor_with_effective_caps(self):
        class Cursor:
            def __init__(self): self.queries = []; self.reads = 0
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def execute(self, query, *params): self.queries.append((query, params))
            def fetchone(self):
                self.reads += 1
                return (321, timedelta(0), timedelta(0), timedelta(0)) if self.reads == 1 else (321, 3000, 1000, 10000)
        cursor = Cursor()
        class Connection:
            autocommit = False
            info = SimpleNamespace(dbname="fixture", host="fixture", get_parameters=lambda: {
                "sslmode": "verify-full", "sslrootcert": str(email_store.DATABASE_CA)})
            pgconn = SimpleNamespace(ssl_in_use=True)
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def cursor(self): return cursor
            def cancel_safe(self, **kwargs): raise AssertionError("unexpected deadline cancellation")
            def close(self): pass
        with patch.object(email_store, "_connection_target", return_value=("synthetic", {"dbname": "fixture", "host": "fixture"}, False)), \
             patch.object(email_store, "_connect", return_value=Connection()):
            with email_store.transaction(read_only=True) as actual:
                self.assertIs(actual, cursor)
        self.assertEqual(cursor.queries[0][0], "set transaction read only")
        self.assertEqual(cursor.queries[2][1], (("3000", "1000", "10000"),))


if __name__ == "__main__":
    unittest.main()
