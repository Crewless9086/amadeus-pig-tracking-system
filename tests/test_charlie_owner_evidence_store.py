import unittest
from unittest.mock import MagicMock, patch

from modules.charlie.domain_observer_store import record_observer_feedback
from modules.charlie.executive_store import upsert_executive_goal


class CharlieOwnerEvidenceStoreTests(unittest.TestCase):
    def test_feedback_requires_explicit_boolean_owner_judgment(self):
        result, status = record_observer_feedback("RUN-1", "REC-1", useful="yes")
        self.assertEqual(status, 400)
        self.assertEqual(result["status"], "observer_feedback_fields_required")

    @patch("modules.charlie.domain_observer_store._connect")
    def test_feedback_is_upserted_by_recommendation_and_owner(self, connect):
        cursor = MagicMock()
        cursor.fetchone.return_value = ("FB-1",)
        connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
        result, status = record_observer_feedback(
            "RUN-1", "REC-1", useful=False, owner_note="Cancelled order is not a payment exception.",
            database_url="postgresql://test",
        )
        self.assertEqual(status, 200)
        self.assertTrue(result["success"])
        self.assertIn("on conflict (recommendation_id,recorded_by) do update", cursor.execute.call_args.args[0])

    def test_goal_requires_explicit_success_metrics(self):
        result, status = upsert_executive_goal({
            "goal_id": "GOAL-1", "title": "Revenue", "objective": "Grow", "business_area": "revenue",
            "success_metrics": [],
        })
        self.assertEqual(status, 400)
        self.assertEqual(result["status"], "executive_goal_fields_required")

    @patch("modules.charlie.executive_store._connect")
    def test_owner_goal_is_recorded_active_without_granting_authority(self, connect):
        cursor = MagicMock()
        cursor.fetchone.return_value = ("GOAL-1",)
        connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
        result, status = upsert_executive_goal({
            "goal_id": "GOAL-1", "title": "Revenue", "objective": "Grow profitable sales",
            "business_area": "revenue", "priority": 100,
            "success_metrics": [{"metric": "monthly_sales_zar", "target": 100000}],
            "constraints": ["preserve stock and payment accuracy"],
        }, database_url="postgresql://test")
        self.assertEqual(status, 200)
        self.assertTrue(result["success"])
        sql = cursor.execute.call_args.args[0]
        self.assertIn("charlie_executive_goals", sql)
        self.assertNotIn("charlie_delegation_policies", sql)



import copy
import hashlib
import json
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from modules.charlie.executive_store import append_executive_goal_engineering_constraint

_GOAL_FIELDS = ("goal_id", "title", "objective", "business_area", "priority", "status", "success_metrics_json", "constraints_json", "created_by", "created_at", "updated_at")

class _ConstraintCursor:
    def __init__(self, connection): self.connection = connection; self.closed = False; self.result = None
    def __enter__(self): return self
    def __exit__(self, *args): self.closed = True
    def execute(self, query, params):
        db = self.connection; sql = " ".join(query.lower().split()); db.queries.append((query, copy.deepcopy(params)))
        if sql.startswith("select goal_id,"):
            if db.read_error: raise RuntimeError("synthetic read failure")
            if db.on_lock:
                db.on_lock(db); db.on_lock = None; db.snapshot = copy.deepcopy((db.row, db.events))
            db.locked = True
            self.result = tuple(copy.deepcopy(db.row[key]) for key in _GOAL_FIELDS) if db.row else None
        elif sql.startswith("update public.charlie_executive_goals"):
            if not db.locked: raise AssertionError("write before row lock")
            assignments = sql.split(" set ", 1)[1].split(" where ", 1)[0].split(",")
            if [value.split("=", 1)[0] for value in assignments] != ["constraints_json", "updated_at"]:
                raise AssertionError("unrelated goal column mutation")
            db.update_attempts += 1
            if db.update_conflict or not db.row or db.row["goal_id"] != params["goal_id"] or db.row["status"] != "active" or db.row["updated_at"] != params["expected_updated_at"]:
                self.result = None; return
            db.row["constraints_json"] = json.loads(params["constraints"])
            db.row["updated_at"] += timedelta(seconds=1)
            if db.corrupt_return: db.row["title"] = "UNEXPECTED TRIGGER CHANGE"
            self.result = tuple(copy.deepcopy(db.row[key]) for key in _GOAL_FIELDS)
        elif sql.startswith("insert into public.operational_events"):
            if db.audit_error is not None: raise db.audit_error
            if db.audit_conflict: self.result = None; return
            event = copy.deepcopy(params); event["payload"] = json.loads(event["payload"]); event["provenance"] = json.loads(event["provenance"])
            db.events.append(event); self.result = (event["event_id"],)
        else: raise AssertionError("unexpected SQL")
    def fetchone(self): return self.result

class _ConstraintConnection:
    def __init__(self, row):
        self.row = copy.deepcopy(row); self.events = []; self.queries = []; self.snapshot = None
        self.autocommit = False; self.closed = False; self.locked = False; self.committed = False; self.rolled_back = False
        self.on_lock = None; self.read_error = False; self.update_conflict = False; self.corrupt_return = False
        self.audit_error = None; self.audit_conflict = False; self.fail_after_commit = False; self.update_attempts = 0; self.bounded_calls = []
    def __enter__(self): self.closed = False; self.snapshot = copy.deepcopy((self.row, self.events)); return self
    def __exit__(self, kind, value, tb):
        if kind: self.row, self.events = copy.deepcopy(self.snapshot); self.rolled_back = True
        else: self.committed = True
        self.closed = True
        if not kind and self.fail_after_commit: raise RuntimeError("synthetic close uncertainty")
    def cursor(self): return _ConstraintCursor(self)

class CharlieGoalConstraintAppendTests(unittest.TestCase):
    def setUp(self):
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.row = {"goal_id": "GOAL-SYNTHETIC-APPEND", "title": "Synthetic goal title", "objective": "SYNTHETIC PRIVATE OBJECTIVE", "business_area": "synthetic", "priority": 0, "status": "active", "success_metrics_json": [{"metric": "retained", "details": [1, False]}], "constraints_json": ["retain first", {"safety": {"nested": [False, None, 7]}}, ["unrelated", 0]], "created_by": "ORIGINAL-CREATOR", "created_at": now - timedelta(days=3), "updated_at": now, "future_unrelated_column": {"keep": [1, 2, 3]}}
        self.entry = {"ceo_engineering": {"allowed_paths": ["modules/charlie/example.py"], "acceptance_criteria": ["Synthetic criterion"], "model_cost_limit": "0"}}
        self.db = _ConstraintConnection(self.row)
        self.kwargs = {"expected_updated_at": now.isoformat(), "expected_version": self.version(self.row), "actor_id": "ROOTLINE-SYNTHETIC", "source_ref": "synthetic:owner-source", "request_id": "1" * 32, "database_url": "synthetic-only"}
    @staticmethod
    def version(row):
        names = ("goal_id", "title", "objective", "business_area", "priority", "status", "success_metrics", "constraints", "created_by", "created_at", "updated_at")
        value = {name: copy.deepcopy(row[field]) for name, field in zip(names, _GOAL_FIELDS)}
        for key in ("created_at", "updated_at"): value[key] = value[key].astimezone(timezone.utc).isoformat()
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    def call(self, **change):
        kwargs = {**self.kwargs, **change}
        def bounded(url, **options):
            self.assertEqual(options, {"read_only": False, "repeatable_read": False})
            self.db.bounded_calls.append((url, options))
            return self.db
        with patch.dict(append_executive_goal_engineering_constraint.__globals__, {"_ceo_bounded_connection": bounded, "_database_url": lambda url: url}):
            return append_executive_goal_engineering_constraint(self.row["goal_id"], copy.deepcopy(self.entry), **kwargs)
    def assert_no_goal_change(self): self.assertEqual(self.db.row, self.row); self.assertEqual(self.db.events, [])
    def test_append_preserves_all_other_fields_entries_and_metadata(self):
        result, code = self.call(); self.assertEqual(code, 200); self.assertTrue(result["success"])
        expected = copy.deepcopy(self.row); expected["constraints_json"].append(self.entry); expected["updated_at"] += timedelta(seconds=1)
        self.assertEqual(self.db.row, expected); self.assertEqual(self.db.update_attempts, 1); self.assertEqual(len(self.db.events), 1)
        self.assertEqual(result["before_version"], self.version(self.row)); self.assertEqual(result["version"], self.version(expected)); self.assertFalse(result["authority_or_dispatch_created"])
        self.assertTrue(self.db.committed and self.db.closed); self.assertFalse(result["retry_permitted"])
        self.assertNotIn(self.row["objective"], json.dumps(result)); self.assertNotIn("modules/charlie/example.py", json.dumps(result))
    def test_exact_attribution_event_has_only_metadata_and_hashes(self):
        result, code = self.call(); self.assertEqual(code, 200); event = self.db.events[0]
        self.assertEqual((event["domain"], event["authority_tier"], event["privacy_class"], event["actor_type"]), ("missions", "observe", "owner_private", "system"))
        self.assertEqual(event["actor_id"], self.kwargs["actor_id"]); self.assertEqual(event["provenance"], {"source_ref": self.kwargs["source_ref"]})
        self.assertEqual(set(event["payload"]), {"actor_id", "source_ref", "request_id", "before_version", "after_version", "rule_sha256"})
        self.assertEqual(event["payload"]["before_version"], self.kwargs["expected_version"]); self.assertEqual(event["payload"]["after_version"], result["version"])
        self.assertNotIn(self.row["objective"], json.dumps(event)); self.assertNotIn("modules/charlie/example.py", json.dumps(event))
    def test_stale_concurrent_writer_is_not_overwritten(self):
        def concurrent(db): db.row["title"] = "CONCURRENT TITLE"; db.row["constraints_json"].append("concurrent entry"); db.row["updated_at"] += timedelta(seconds=5)
        self.db.on_lock = concurrent
        result, code = self.call(); self.assertEqual(code, 409); self.assertEqual(result["status"], "executive_goal_constraint_version_changed")
        self.assertEqual(self.db.row["title"], "CONCURRENT TITLE"); self.assertEqual(self.db.row["constraints_json"][-1], "concurrent entry"); self.assertEqual(self.db.update_attempts, 0); self.assertEqual(self.db.events, [])
    def test_preimage_hash_catches_same_timestamp_changed_fields(self):
        self.db.on_lock = lambda db: db.row.update(objective="CONCURRENT OBJECTIVE SAME TIMESTAMP")
        result, code = self.call(); self.assertEqual(code, 409); self.assertEqual(result["status"], "executive_goal_constraint_version_changed"); self.assertEqual(self.db.row["objective"], "CONCURRENT OBJECTIVE SAME TIMESTAMP"); self.assertEqual(self.db.update_attempts, 0)
    def test_missing_inactive_and_duplicate_rules_never_write(self):
        for mode in ("missing", "inactive", "existing", "duplicate", "ambiguous"):
            self.setUp()
            if mode == "missing": self.db.row = None
            elif mode == "inactive": self.db.row["status"] = "completed"
            elif mode == "existing": self.db.row["constraints_json"].append(copy.deepcopy(self.entry))
            elif mode == "duplicate": self.db.row["constraints_json"] += [copy.deepcopy(self.entry), copy.deepcopy(self.entry)]
            else: self.db.row["constraints_json"].append({"ceo_engineering": {}, "unrelated": True})
            if self.db.row: self.kwargs.update(expected_updated_at=self.db.row["updated_at"].isoformat(), expected_version=self.version(self.db.row))
            original = copy.deepcopy(self.db.row); result, code = self.call()
            self.assertIn(code, (404, 409)); self.assertFalse(result["success"]); self.assertEqual(self.db.row, original); self.assertEqual(self.db.update_attempts, 0); self.assertEqual(self.db.events, [])
    def test_invalid_rule_protected_scope_and_cost_never_write(self):
        variants = [{"extra": {}}, {"ceo_engineering": {}}, {"ceo_engineering": {**self.entry["ceo_engineering"], "allowed_paths": ["../escape.py"]}}, {"ceo_engineering": {**self.entry["ceo_engineering"], "allowed_paths": [".env"]}}, {"ceo_engineering": {**self.entry["ceo_engineering"], "model_cost_limit": "NaN"}}, {"ceo_engineering": {**self.entry["ceo_engineering"], "source_message_id": "unverified"}}]
        for entry in variants:
            self.setUp(); self.entry = entry; result, code = self.call(); self.assertEqual(code, 400); self.assert_no_goal_change(); self.assertEqual(self.db.update_attempts, 0)
    def test_attribution_and_version_fields_are_mandatory_before_connect(self):
        for change in ({"actor_id": None}, {"source_ref": ""}, {"source_ref": "line\ncontrol"}, {"request_id": "bad"}, {"expected_version": None}, {"expected_updated_at": None}):
            with patch.dict(append_executive_goal_engineering_constraint.__globals__, {"_ceo_bounded_connection": lambda *args, **kwargs: self.fail("must refuse before connection")}):
                result, code = append_executive_goal_engineering_constraint(self.row["goal_id"], self.entry, **{**self.kwargs, **change})
            self.assertEqual(code, 400); self.assertFalse(result["retry_permitted"])
    def test_event_validation_failure_rolls_back_goal_update(self):
        with patch("modules.charlie.operational_events.build_event", return_value={"accepted": False}): result, code = self.call()
        self.assertEqual(code, 503); self.assertTrue(result["reconciliation_required"]); self.assertTrue(self.db.rolled_back); self.assert_no_goal_change()
    def test_event_insert_failure_rolls_back_goal_update(self):
        self.db.audit_error = RuntimeError("synthetic audit failure"); result, code = self.call()
        self.assertEqual(code, 503); self.assertTrue(self.db.rolled_back); self.assert_no_goal_change(); self.assertFalse(result["retry_permitted"])
    def test_event_conflict_rolls_back_goal_update(self):
        self.db.audit_conflict = True; result, code = self.call(); self.assertEqual(code, 503); self.assertTrue(self.db.rolled_back); self.assert_no_goal_change()
    def test_update_return_mismatch_rolls_back_and_is_unknown(self):
        for mode in ("conflict", "trigger"):
            self.setUp(); self.db.update_conflict = mode == "conflict"; self.db.corrupt_return = mode == "trigger"
            result, code = self.call(); self.assertEqual(code, 503); self.assertTrue(result["reconciliation_required"]); self.assertTrue(self.db.rolled_back); self.assert_no_goal_change()
    def test_close_uncertainty_never_reports_success_or_retries(self):
        self.db.fail_after_commit = True; result, code = self.call(); self.assertEqual(code, 503); self.assertTrue(result["reconciliation_required"]); self.assertFalse(result["retry_permitted"])
        self.assertEqual(len(self.db.events), 1); self.assertEqual(self.db.update_attempts, 1)  # Synthetic commit may have happened; never infer rollback.
    def test_baseexception_deadline_propagates_through_owned_context(self):
        class SyntheticDeadline(BaseException): pass
        self.db.audit_error = SyntheticDeadline()
        with self.assertRaises(SyntheticDeadline): self.call()
        self.assertTrue(self.db.rolled_back); self.assert_no_goal_change()
    def test_repeat_append_refuses_existing_rule_without_second_event(self):
        first, code = self.call(); self.assertEqual(code, 200)
        self.kwargs.update(expected_updated_at=self.db.row["updated_at"].isoformat(), expected_version=self.version(self.db.row))
        result, code = self.call(); self.assertEqual(code, 409); self.assertEqual(result["status"], "executive_goal_engineering_constraint_present"); self.assertEqual(len(self.db.events), 1); self.assertEqual(self.db.update_attempts, 1)
    def test_read_error_or_autocommit_never_mutates(self):
        for mode in ("read", "autocommit"):
            self.setUp(); self.db.read_error = mode == "read"; self.db.autocommit = mode == "autocommit"
            result, code = self.call(); self.assertEqual(code, 503); self.assertFalse(result["reconciliation_required"]); self.assert_no_goal_change(); self.assertEqual(self.db.update_attempts, 0)


    def call_existing_bounded_helper(self, transaction):
        with patch("modules.charlie.email_store.transaction", transaction), patch.dict(append_executive_goal_engineering_constraint.__globals__, {"_database_url": lambda url: url}):
            return append_executive_goal_engineering_constraint(self.row["goal_id"], copy.deepcopy(self.entry), **self.kwargs)
    def test_actual_existing_bounded_helper_forwards_owned_RW_flags(self):
        calls = []
        @contextmanager
        def transaction(**options):
            calls.append(options)
            with self.db as connection:
                yield types.SimpleNamespace(connection=connection)
        result, code = self.call_existing_bounded_helper(transaction)
        self.assertEqual(code, 200); self.assertTrue(result["success"])
        self.assertEqual(calls, [{"database_url": "synthetic-only", "connect_factory": None, "read_only": False, "repeatable_read": False}])
        self.assertTrue(self.db.committed and self.db.closed); self.assertEqual(len(self.db.events), 1)
    def test_existing_bounded_utility_refusal_before_yield_never_mutates(self):
        calls = []
        @contextmanager
        def transaction(**options):
            calls.append(options)
            raise ValueError("synthetic existing target/bootstrap refusal")
            yield None
        result, code = self.call_existing_bounded_helper(transaction)
        self.assertEqual(code, 503); self.assertFalse(result["reconciliation_required"])
        self.assertFalse(result["retry_permitted"]); self.assertEqual(len(calls), 1)
        self.assertEqual(self.db.queries, []); self.assertEqual(self.db.update_attempts, 0); self.assert_no_goal_change()
    def test_existing_bounded_context_late_failure_rolls_back_no_success(self):
        @contextmanager
        def transaction(**options):
            with self.db as connection:
                yield types.SimpleNamespace(connection=connection)
                raise RuntimeError("synthetic bounded context cleanup refusal")
        result, code = self.call_existing_bounded_helper(transaction)
        self.assertEqual(code, 503); self.assertTrue(result["reconciliation_required"])
        self.assertFalse(result["retry_permitted"]); self.assertTrue(self.db.rolled_back)
        self.assertFalse(self.db.committed); self.assertTrue(self.db.closed); self.assert_no_goal_change()


if __name__ == "__main__":
    unittest.main()
