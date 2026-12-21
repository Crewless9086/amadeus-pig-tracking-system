import copy
import hashlib
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from contextlib import contextmanager

from modules.charlie import admin_work as work, private_tools as tools, executive_store, email_store
from modules.agents import charlie_release_auditor as auditor


BINDING = "OWNER-FIXTURE"
AWI = "AWI-1234567890ABCDEF1234"
LEASE = {"binding_id": BINDING, "service_id": "srv-fixture", "source_revision": "a" * 40,
    "instance_id": "srv-fixture-instance", "process_nonce": "11111111-1111-4111-8111-111111111111",
    "lease_id": "22222222-2222-4222-8222-222222222222", "generation": 3,
    "policy_scope_sha256": "b" * 64}


def descriptor(number=1524):
    return {"version": "charlie_admin_task_v1", "type": "github_pr_scope_read",
        "binding_id": BINDING, "policy_id": "POLICY-FIXTURE", "goal_id": "GOAL-FIXTURE",
        "capability": "github_pr_scope_read", "resource_id": work.ADMIN_TASK_RESOURCE,
        "effect": "read_only", "arguments": {"repository": work.ADMIN_TASK_REPOSITORY,
                                                  "pull_request_number": number}}


class MemoryCursor:
    def __init__(self):
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        task = descriptor()
        self.row = [AWI, BINDING, "Read scope", "", "open", work.ADMIN_TASK_AGENT,
            "Read only", None, now, now, {},
            {"admin_task": task, "admin_task_sha256": work.admin_task_sha256(task)}, None]
        self.queries = []
        self.value = None

    def __enter__(self): return self
    def __exit__(self, *_): return False
    def execute(self, query, params):
        self.queries.append((query, params))
        if query.startswith("select"):
            self.value = tuple(self.row)
        elif query.startswith("update public.charlie_control_commands"):
            self.value = (params["command"],)
        elif query.startswith("update public.charlie_admin_work_items"):
            if "run" in params:
                self.row[4], self.row[12] = "in_progress", params["run"]
            else:
                self.row[4], self.row[10] = params["status"], json.loads(params["result"])
                self.row[6] = params["next"]
            self.row[11] = json.loads(params["evidence"])
            self.value = tuple(self.row)
        else:
            raise AssertionError("Unexpected SQL in pure test")
    def fetchone(self): return self.value


class MemoryConnection:
    def __init__(self, cursor): self.cursor_value = cursor
    def __enter__(self):
        self.before = copy.deepcopy(self.cursor_value.row)
        return self
    def __exit__(self, kind, *_):
        if kind: self.cursor_value.row = self.before
        return False
    def cursor(self): return self.cursor_value


def synthetic_result(number=1524):
    return {"success": True, "read_completed": True, "capability": "github_pr_scope_read",
        "review_target": descriptor(number)["arguments"], "write_authority": False,
        "confidence": .99, "sources": [{"name": "fixture"}], "freshness": {"mode": "fixture"},
        "agent": {"agent_id": work.ADMIN_TASK_AGENT, "run_id": "ARUN-fixture", "evidence_sufficient": True}}


class SyntheticGuard:
    def __call__(self): return True
    def remaining_seconds(self): return 90


class TypedAdminTests(unittest.TestCase):
    def setUp(self):
        self.cursor = MemoryCursor()
        self.db = {"database_url": "synthetic", "connect_factory": lambda _: MemoryConnection(self.cursor)}
        @contextmanager
        def transaction(**kwargs):
            self.assertIs(kwargs["read_only"], False)
            self.assertEqual(kwargs["database_url"], "synthetic")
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

    def authorize(self, cursor, lease, **args):
        self.assertIs(cursor, self.cursor)
        self.assertIs(lease, LEASE)
        self.assertEqual(args["capability"], work.ADMIN_TASK_CAPABILITY)
        self.assertEqual(args["resource_id"], work.ADMIN_TASK_RESOURCE)
        run = "CLAIM-" + hashlib.sha256(("ceo-admin-run:" + args["idempotency_key"]).encode()).hexdigest()[:32]
        return {"allowed": True, "created": True, "command_id": "CMD-fixture",
                "policy_id": "POLICY-FIXTURE", "claim_run_id": run}

    def claim(self, **overrides):
        options = {"worker_lease": LEASE, "expected_version": work.work_version(work._item(self.cursor.row)), **self.db}
        options.update(overrides)
        return work.claim_typed_worker_run(BINDING, AWI, **options)

    def finish(self, claim, result=None, **overrides):
        options = {"worker_lease": LEASE, "command_id": claim["command_id"],
            "expected_run_id": claim["run_claim"], "result": synthetic_result() if result is None else result, **self.db}
        options.update(overrides)
        return work.record_typed_worker_result(BINDING, AWI, **options)

    def test_descriptor_is_closed_and_never_grants_authority(self):
        self.assertEqual(work.validate_admin_task(descriptor(), BINDING), descriptor())
        for key, value in (("effect", "merge"), ("binding_id", "OTHER"), ("capability", "shell"),
                           ("resource_id", "github_repository:another/repository")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                work.validate_admin_task({**descriptor(), key: value}, BINDING)
        for number in (True, 0, -1, "1524", 2147483648):
            with self.subTest(number=number), self.assertRaises(ValueError):
                work.validate_admin_task(descriptor(number), BINDING)
        with self.assertRaises(ValueError):
            work.validate_admin_task({**descriptor(), "callback": "arbitrary"}, BINDING)

    def test_default_none_refuses_before_database_or_agent(self):
        with patch.object(work, "_connect", side_effect=AssertionError("must not connect")):
            result, code = self.claim(worker_lease=None)
        self.assertEqual(code, 403)
        with patch.object(tools, "delegate_to_agent") as agent:
            _, code = tools.execute_admin_task(BINDING, AWI)
        self.assertEqual(code, 403)
        agent.assert_not_called()

    def test_positive_claim_uses_same_cursor_gate_and_canonical_run(self):
        with patch.object(executive_store, "authorize_and_record_ceo_admin_command", self.authorize, create=True):
            claim, code = self.claim()
        self.assertEqual(code, 200)
        self.assertEqual(self.cursor.row[4], "in_progress")
        self.assertEqual(self.cursor.row[12], claim["run_claim"])
        self.assertEqual(self.cursor.row[11]["admin_task_command_id"], claim["command_id"])
        self.assertEqual(self.cursor.queries[0][0], "QUALIFIED_TRANSACTION")
        self.assertEqual(self.cursor.queries[1][0], "CURRENT_CEO_GUARD")
        self.assertIn("for update", self.cursor.queries[2][0])

    def test_owned_entry_composes_actual_claim_typed_agent_and_fenced_result(self):
        version = work.work_version(work._item(self.cursor.row))
        def claim(binding, item, **kwargs):
            return work.claim_typed_worker_run(binding, item, **{**kwargs, **self.db})
        def finish(binding, item, **kwargs):
            return work.record_typed_worker_result(binding, item, **{**kwargs, **self.db})
        def delegate(agent_id, request):
            self.assertEqual(agent_id, work.ADMIN_TASK_AGENT)
            self.assertEqual(request["capability"], work.ADMIN_TASK_CAPABILITY)
            result = synthetic_result()
            self.assertEqual(request["known_context"], result["review_target"])
            return result, 200
        with patch.object(tools, "get_work_item", return_value=({"success": True, "work_item": work._item(self.cursor.row)}, 200)) as current_read, \
             patch.object(executive_store, "authorize_and_record_ceo_admin_command", self.authorize, create=True), \
             patch.object(executive_store, "verify_ceo_admin_command", return_value={"allowed": True}, create=True), \
             patch.object(tools, "claim_typed_worker_run", claim), \
             patch.object(tools, "record_typed_worker_result", finish), \
             patch.object(tools, "delegate_to_agent", side_effect=delegate) as agent:
            result, code = tools.execute_admin_task(BINDING, AWI,
                worker_lease=LEASE, expected_version=version, guard=SyntheticGuard(), **self.db)
        self.assertEqual(code, 200)
        self.assertEqual(result["work_item"]["status"], "done")
        self.assertFalse(result["business_completed"])
        agent.assert_called_once()

        current_read.assert_called_once_with(BINDING, AWI, read_bounded=True, **self.db)

    def test_denial_duplicate_version_and_descriptor_mutation_do_not_claim(self):
        for gate in ({"allowed": False}, {"allowed": True, "created": False}):
            with patch.object(executive_store, "authorize_and_record_ceo_admin_command", return_value=gate, create=True):
                _, code = self.claim()
            self.assertIn(code, (403, 409))
            self.assertEqual(self.cursor.row[4], "open")
        with patch.object(executive_store, "authorize_and_record_ceo_admin_command", create=True) as gate:
            _, code = self.claim(expected_version="A" * 12)
            self.cursor.row[11]["admin_task"]["arguments"]["pull_request_number"] = 9
            _, changed = self.claim()
        self.assertEqual((code, changed), (409, 409))
        gate.assert_not_called()

    def test_result_is_fenced_and_read_done_is_not_business_or_delivery(self):
        with patch.object(executive_store, "authorize_and_record_ceo_admin_command", self.authorize, create=True):
            claim, _ = self.claim()
        with patch.object(executive_store, "verify_ceo_admin_command", return_value={"allowed": True}, create=True):
            result, code = self.finish(claim)
        self.assertEqual(code, 200)
        self.assertEqual(result["work_item"]["status"], "done")
        self.assertFalse(result["business_completed"])
        self.assertFalse(result["delivery_confirmed"])
        self.assertFalse(result["work_item"]["evidence"]["write_authority"])

    def test_late_cross_command_and_revoked_results_cannot_overwrite(self):
        with patch.object(executive_store, "authorize_and_record_ceo_admin_command", self.authorize, create=True):
            claim, _ = self.claim()
        with patch.object(executive_store, "verify_ceo_admin_command", create=True) as verify:
            _, old = self.finish(claim, expected_run_id="CLAIM-old")
            _, foreign = self.finish(claim, command_id="CMD-other")
        self.assertEqual((old, foreign), (409, 409)); verify.assert_not_called()
        with patch.object(executive_store, "verify_ceo_admin_command", return_value={"allowed": False}, create=True):
            _, denied = self.finish(claim)
        self.assertEqual(denied, 403)
        self.assertEqual(self.cursor.row[4], "in_progress")

    def test_unverified_or_wrong_subject_result_remains_waiting(self):
        with patch.object(executive_store, "authorize_and_record_ceo_admin_command", self.authorize, create=True):
            claim, _ = self.claim()
        with patch.object(executive_store, "verify_ceo_admin_command", return_value={"allowed": True}, create=True):
            result, code = self.finish(claim, result=synthetic_result(999))
        self.assertEqual(code, 200)
        self.assertEqual(result["work_item"]["status"], "waiting_external")
        self.assertFalse(result["work_item"]["evidence"]["read_completed"])

    def test_legacy_claim_and_resume_cannot_consume_typed_task(self):
        _, code = work.claim_worker_run(BINDING, AWI, **self.db)
        self.assertEqual(code, 409)
        with patch.object(tools, "get_work_item", return_value=({"work_item": work._item(self.cursor.row)}, 200)), \
             patch.object(tools, "_run_admin_review") as legacy:
            _, code = tools._admin_work("admin_work_resume", {"work_item_id": AWI}, {"binding_id": BINDING})
        self.assertEqual(code, 409); legacy.assert_not_called()


class PublicPrMetadataTests(unittest.TestCase):
    def read(self, number=1524, after=None, files=None):
        metadata = {"number": number, "head": {"sha": "a" * 40},
            "base": {"sha": "b" * 40, "repo": {"full_name": auditor.REPOSITORY}},
            "changed_files": 1, "state": "open", "merged": False}
        bodies = iter((metadata, [{"filename": "modules/example.py"}] if files is None else files,
                       metadata if after is None else after))
        seen = []
        class Response:
            status = 200
            def __init__(self, body): self.body = json.dumps(body).encode()
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self, limit): return self.body
        def opener(request, timeout):
            self.assertEqual(request.get_method(), "GET")
            self.assertFalse(request.has_header("Authorization"))
            seen.append(request.full_url)
            return Response(next(bodies))
        result = auditor.review_pr_metadata({"known_context": descriptor(number)["arguments"]}, http_open=opener)
        return result, seen

    def test_general_read_has_three_fixed_gets_and_no_release_gate(self):
        result, calls = self.read()
        self.assertTrue(result["read_completed"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], calls[2])
        self.assertTrue(all(url.startswith("https://api.github.com/repos/" + auditor.REPOSITORY + "/pulls/1524") for url in calls))
        self.assertNotIn("release_gate_passed", result)
        self.assertFalse(result["business_completed"])
        self.assertFalse(result["write_authority"])

    def test_moving_partial_foreign_and_boolean_targets_are_refused(self):
        changed = {"number": 1524, "head": {"sha": "c" * 40},
            "base": {"sha": "b" * 40, "repo": {"full_name": auditor.REPOSITORY}},
            "changed_files": 1, "state": "open", "merged": False}
        self.assertFalse(self.read(after=changed)[0]["success"])
        self.assertFalse(self.read(files=[])[0]["success"])
        for args in ({"repository": "another/repository", "pull_request_number": 1524},
                     descriptor(True)["arguments"]):
            with patch.object(auditor.urllib.request, "build_opener") as network:
                result = auditor.review_pr_metadata({"known_context": args})
            self.assertFalse(result["success"]); network.assert_not_called()
        self.assertFalse(auditor.review_release_pr({"known_context": descriptor()["arguments"]})["success"])


if __name__ == "__main__":
    unittest.main()
