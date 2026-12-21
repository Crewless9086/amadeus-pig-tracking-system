import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from modules.charlie.mission_store import (
    agent_sequence_for_mission,
    build_mission_review_packet,
    consume_final_agent_artifact,
    finalize_owner_review_transaction,
    get_mission,
    list_missions,
    list_owner_work_missions,
    owner_execution_hold_status,
    mission_control_snapshot,
    mission_status_summary,
    normalize_approval_level,
    record_mission_review_decision,
    record_mission,
    record_mission_event,
    update_mission_queue_priority,
    update_mission_status,
    transition_mission_review_state,
    update_mission_vault,
    _mission_queue_class,
    _mission_metadata,
    _orchestration_throughput_rows,
    _normalize_review_send_back_stage,
    _return_workflow_to_stage,
    _update_workflow_items,
)
from modules.charlie import vault_store


def _canonical_mission_read_row(metadata, status="new"):
    if not isinstance(metadata, dict):
        raise ValueError("explicit_fixture_metadata_required")
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    return ("MISSION-1", status, "telegram", "12345", "67890", "Fixture mission", "Fixture mission",
        "P1", "feature build", "LEVEL 3", "", "", "not_written", metadata, now, now)


@contextmanager
def _classification_transaction(*, read_only=False, repeatable_read=False, database_url=None, connect_factory=None):
    # Model only the explicit RO/RR utility boundary. Production classification
    # and same-cursor verification stay real; typed RW authority is not faked.
    if read_only is not True or repeatable_read is not True or not callable(connect_factory):
        raise AssertionError("unexpected_typed_or_unbounded_fixture_transaction")
    with connect_factory(database_url) as connection:
        with connection.cursor() as cursor:
            yield cursor


class FakeConnection:
    def __init__(self, rows=None):
        self.cursor_instance = FakeCursor(rows or [])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def cursor(self):
        return self.cursor_instance


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []
        self.inserted_metadata = None
        self.classification_metadata = rows[0][0] if len(rows) == 1 and len(rows[0]) == 1 and isinstance(rows[0][0], dict) else None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params or {}))
        if "insert into public.charlie_missions" in sql and isinstance(params, dict):
            raw = params.get("metadata_json")
            if isinstance(raw, str):
                import json
                self.inserted_metadata = json.loads(raw)

    def fetchall(self):
        if (
            self.executed
            and "select metadata_json from public.charlie_missions" in self.executed[-1][0]
            and self.inserted_metadata is not None
        ):
            return [(self.inserted_metadata,)]
        return list(self.rows)

    def _classification_query(self):
        query = " ".join(self.executed[-1][0].split()).lower() if self.executed else ""
        return query in {
            "select coalesce(metadata_json,'{}'::jsonb) from public.charlie_missions where mission_id=%s",
            "select metadata_json from public.charlie_missions where mission_id=%s",
        }

    def fetchone(self):
        if self._classification_query():
            return (self.classification_metadata,) if isinstance(self.classification_metadata, dict) else None
        return self.rows[0] if self.rows else ("inserted",)


class SequencedCursor(FakeCursor):
    def __init__(self, result_sets):
        super().__init__([])
        self.result_sets = list(result_sets)

    def fetchall(self):
        return list(self.result_sets.pop(0))


class FailingCursor(FakeCursor):
    def execute(self, sql, params=None):
        super().execute(sql, params)
        if "insert into public.charlie_agent_runs" in sql:
            raise RuntimeError("column agent does not exist")


class ConflictCursor(FakeCursor):
    def fetchone(self):
        return None


class CorruptOrchestrationCursor(FakeCursor):
    def fetchall(self):
        if (
            self.executed
            and "select metadata_json from public.charlie_missions" in self.executed[-1][0]
        ):
            return [({"agent_workflow": [{"agent": "source_mapper", "status": "active"}]},)]
        return super().fetchall()


class MissionInsertFailingCursor(FakeCursor):
    def execute(self, sql, params=None):
        if "insert into public.charlie_missions" in sql:
            raise RuntimeError("injected replacement insert failure")
        super().execute(sql, params)


class FinalizationCursor(FakeCursor):
    def __init__(self, metadata):
        super().__init__([])
        self.metadata = metadata
        self.classification_metadata = metadata

    def fetchone(self):
        if self._classification_query():
            return super().fetchone()
        return ("in_progress", self.metadata)

    def fetchall(self):
        return [("MISSION-1",)]


def _bound_artifact(agent, summary="pass", revision=None, fingerprint="candidate-fp", parent="ARTIFACT-PARENT"):
    revision = revision or ("1" * 40)
    artifact = {
        "agent": agent,
        "summary": summary,
        "source_commit": revision,
        "candidate_revision": revision,
        "expected_revision": revision,
        "candidate_fingerprint": fingerprint,
        "evidence_lineage": {"source_commit": revision, "candidate_fingerprint": fingerprint},
    }
    if agent in {"tester", "qa_red_team", "product_reviewer", "business_reviewer", "security_reviewer", "evidence_reviewer", "visual_qa_reviewer", "reviewer", "publisher"}:
        artifact["tested_revision"] = revision
    if agent not in {"risk_agent", "architect"}:
        artifact["parent_artifact_id"] = parent
        artifact["input_artifact_ids"] = [parent]
    return artifact


class CharlieMissionStoreTests(unittest.TestCase):
    def setUp(self):
        classification = patch("modules.charlie.email_store.transaction", _classification_transaction)
        classification.start()
        self.addCleanup(classification.stop)

    def test_mission_control_snapshot_uses_canonical_current_portfolio_projection(self):
        connection = FakeConnection([])

        result, status_code = mission_control_snapshot(
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        statements = connection.cursor_instance.executed
        self.assertEqual(len(statements), 1)
        sql, _params = statements[0]
        self.assertIn("with eligible_mission_ids as materialized", sql)
        self.assertIn("select mission_id", sql)
        self.assertIn("join eligible_mission_ids using (mission_id)", sql)
        self.assertIn("jsonb_typeof(metadata_json->'mission_control_projection')", sql)
        self.assertLess(sql.index("jsonb_typeof(metadata_json->'mission_control_projection')"),
                        sql.index("limit %(limit)s"))
        self.assertNotIn("group by status", sql)

    def test_owner_review_packet_projects_authoritative_orchestration(self):
        orchestration = {
            "version": "charlie_adaptive_orchestration_v1",
            "generation_identity": "a" * 24,
            "tier": "T0",
            "selected_agents": [{"agent": "source_mapper"}],
            "skipped_agents": [{"agent": "builder", "reason": "read only"}],
            "budgets": {"maximum_elapsed_minutes": 20},
        }
        binding = {
            "version": "charlie_orchestration_binding_v1",
            "identity": "b" * 64,
            "generation_identity": "a" * 24,
            "validated": True,
        }
        packet = build_mission_review_packet({
            "mission_id": "M-T0",
            "metadata": {
                "orchestration": orchestration,
                "orchestration_binding": binding,
            },
            "agent_workflow": [{"agent": "source_mapper", "status": "active"}],
        })
        self.assertEqual(packet["orchestration"], orchestration)
        self.assertEqual(packet["orchestration_binding"], binding)

    def test_owner_review_packet_projects_legacy_supersession_relationship(self):
        supersession = {
            "status": "current_contract_replacement",
            "reason": "legacy_duplicate_not_reusable",
            "supersedes_mission_id": "LEGACY-1",
            "replacement_mission_id": "REPLACEMENT-1",
        }
        packet = build_mission_review_packet({
            "mission_id": "REPLACEMENT-1",
            "metadata": {"supersession": supersession},
        })
        self.assertEqual(packet["supersession"], supersession)

    def test_atomic_finalizer_is_only_path_to_pr_ready(self):
        revision = "abc123"
        packet = {
            "review_status": "ready_for_owner_review",
            "tested_revision": revision,
            "execution_artifacts": {"execution_id": "EXEC-1"},
            "github_gate": {"passed": True, "head_revision": revision},
            "evidence_reconciliation": {
                "passed": True,
                "active_blockers": [],
                "requires_revalidation": [],
                "candidate_manifest": {"source_commit": revision},
            },
        }
        cursor = FinalizationCursor({
            "agent_workflow": [
                {"agent": "builder", "status": "complete"},
                {"agent": "reviewer", "status": "complete"},
            ],
        })
        connection = FakeConnection()
        connection.cursor_instance = cursor

        result, status_code = finalize_owner_review_transaction(
            "MISSION-1", packet,
            execution_id="EXEC-1", candidate_revision=revision,
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(result["mission_status"], "pr_ready")
        update_sql, update_values = next((sql, values) for sql, values in cursor.executed if "set status = 'pr_ready'" in sql)
        self.assertIn("set status = 'pr_ready'", update_sql)
        self.assertEqual(update_values["review_packet"].find('"review_generation": "EXEC-1:abc123"') >= 0, True)
        first_sql = " ".join(cursor.executed[0][0].split()).lower()
        self.assertIn("select status, coalesce(metadata_json, '{}'::jsonb)", first_sql)
        self.assertIn("where mission_id = %(mission_id)s", first_sql)
        self.assertIn("for update", first_sql)
        self.assertEqual(sum(sql.lstrip().lower().startswith("select")
                             and "from public.charlie_missions" in sql.lower()
                             for sql, _ in cursor.executed), 1)
        self.assertTrue(any("atomic_finalisation" in str(params) for _, params in cursor.executed))

    def test_atomic_finalizer_refuses_failing_evidence_before_db_write(self):
        packet = {
            "tested_revision": "abc123",
            "execution_artifacts": {"execution_id": "EXEC-1"},
            "evidence_reconciliation": {
                "passed": False,
                "active_blockers": [{"agent": "security_reviewer"}],
                "requires_revalidation": [],
                "candidate_manifest": {"source_commit": "abc123"},
            },
        }
        result, status_code = finalize_owner_review_transaction(
            "MISSION-1", packet, execution_id="EXEC-1", candidate_revision="abc123",
            database_url="postgres://unit-test", connect_factory=lambda _: FakeConnection(),
        )
        self.assertEqual(status_code, 409)
        self.assertEqual(result["status"], "finalization_evidence_not_ready")

    def test_atomic_finalizer_refuses_unverified_github_head(self):
        revision = "abc123"
        packet = {
            "tested_revision": revision,
            "execution_artifacts": {"execution_id": "EXEC-1"},
            "github_gate": {"passed": True, "head_revision": "different"},
            "evidence_reconciliation": {
                "passed": True,
                "active_blockers": [],
                "requires_revalidation": [],
                "candidate_manifest": {"source_commit": revision},
            },
        }
        result, status_code = finalize_owner_review_transaction(
            "MISSION-1", packet, execution_id="EXEC-1", candidate_revision=revision,
            database_url="postgres://unit-test", connect_factory=lambda _: FakeConnection(),
        )
        self.assertEqual(status_code, 409)
        self.assertEqual(result["status"], "finalization_github_gate_not_ready")

    def test_review_state_transition_updates_status_and_packet_atomically(self):
        connection = FakeConnection([("MISSION-1",)])
        result, status_code = transition_mission_review_state(
            "MISSION-1",
            "approved",
            {"review_status": "internal_recovery_queued", "return_to_stage": "publisher"},
            expected_status="blocked",
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        update_sql, params = connection.cursor_instance.executed[0]
        self.assertIn("metadata_json = (coalesce(metadata_json", update_sql)
        self.assertIn("- 'execution_lease'", update_sql)
        self.assertNotIn("metadata = coalesce(metadata,", update_sql)
        self.assertIn("jsonb_build_object('review_packet'", update_sql)
        self.assertEqual(params["status"], "approved")
        self.assertIn("internal_recovery_queued", params["review_packet"])

    def test_blocked_review_transition_persists_exact_recovery_target_and_full_packet(self):
        connection = FakeConnection([("MISSION-1",)])
        packet = {
            "review_status": "workflow_not_ready",
            "blocked_agent": "idea_expander",
            "blocked_reason": "Legacy evidence requires a targeted refresh.",
            "return_to_stage": "idea_expander",
            "owner_review_gate_failure": {"fingerprint": "same-condition", "occurrence": 1},
            "pr_url": "https://github.com/example/repo/pull/320",
            "agent_artifacts": {"reviewer": {"summary": "passed"}},
        }

        result, status_code = transition_mission_review_state(
            "MISSION-1",
            "blocked",
            packet,
            expected_status="in_progress",
            owner_decision=packet["blocked_reason"],
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        update_sql, params = connection.cursor_instance.executed[0]
        stored = __import__("json").loads(params["review_packet"])
        self.assertIn("jsonb_build_object('review_packet'", update_sql)
        self.assertEqual(params["expected_status"], "in_progress")
        self.assertEqual(stored["blocked_agent"], "idea_expander")
        self.assertEqual(stored["return_to_stage"], "idea_expander")
        self.assertEqual(stored["owner_review_gate_failure"]["occurrence"], 1)
        self.assertIn("reviewer", stored["agent_artifacts"])

    def test_final_artifact_consumption_advances_tester_to_qa_once(self):
        metadata = {
            "agent_workflow": [
                {"agent": "builder", "status": "complete", "findings": "Built."},
                {"agent": "tester", "status": "active"},
                {"agent": "qa_red_team", "status": "pending"},
            ],
            "review_packet": {"agent_artifacts": {"builder": {"summary": "Built."}}},
            "mission_vault": {},
        }
        connection = FakeConnection([(metadata,)])
        artifact = _bound_artifact("tester", "Focused tests passed.")
        artifact["quality_gate"] = {"passed": True}
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "tester", "EXEC-1", 1, artifact, "a" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(result["status"], "final_artifact_consumed")
        self.assertEqual(result["next_agent"], "qa_red_team")
        update_params = next(params for sql, params in connection.cursor_instance.executed if "set metadata_json" in sql)
        persisted = __import__("json").loads(update_params["metadata_json"])
        self.assertEqual([item["status"] for item in persisted["agent_workflow"]], ["complete", "complete", "active"])
        self.assertIn("builder", persisted["review_packet"]["agent_artifacts"])
        self.assertEqual(persisted["final_artifact_ingestion"]["last_claim"]["sha256"], "a" * 64)

    def test_final_artifact_duplicate_is_read_only(self):
        artifact = _bound_artifact("tester")
        identity = f"MISSION-1:EXEC-1:tester:1:{artifact['candidate_revision']}:{artifact['candidate_fingerprint']}:{'b' * 64}"
        metadata = {"final_artifact_ingestion": {"claims": [{"identity": identity, "agent": "tester"}]}}
        connection = FakeConnection([(metadata,)])
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "tester", "EXEC-1", 1, artifact, "b" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 200)
        self.assertEqual(result["status"], "final_artifact_already_consumed")
        statements = connection.cursor_instance.executed
        self.assertEqual(len(statements), 1)  # Reuse the original locked read; no duplicate classification SQL.
        self.assertTrue(all(sql.lstrip().lower().startswith("select") for sql, _ in statements))
        first_sql = " ".join(statements[0][0].split()).lower()
        self.assertIn("select metadata_json from public.charlie_missions", first_sql)
        self.assertIn("for update", first_sql)

    def test_final_artifact_reconciles_when_stage_already_advanced(self):
        metadata = {
            "agent_workflow": [
                {"agent": "tester", "status": "complete"},
                {"agent": "qa_red_team", "status": "active"},
            ],
            "review_packet": {},
        }
        connection = FakeConnection([(metadata,)])
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "tester", "EXEC-OLD", 1, _bound_artifact("tester", "Tests passed."), "c" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 200)
        self.assertEqual(result["status"], "final_artifact_reconciled_after_advance")
        self.assertTrue(result["claim"]["reconciled_after_advance"])

    def test_final_artifact_consumes_active_targeted_backflow_stage_with_earlier_pending_stage(self):
        metadata = {
            "agent_workflow": [
                {"agent": "risk_agent", "status": "pending"},
                {"agent": "builder", "status": "active"},
                {"agent": "tester", "status": "complete"},
            ],
            "review_packet": {},
        }
        connection = FakeConnection([(metadata,)])
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "builder", "EXEC-BACKFLOW", 1,
            _bound_artifact("builder", "Bounded correction completed."), "d" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(result["status"], "final_artifact_consumed")
        update_params = next(params for sql, params in connection.cursor_instance.executed if "set metadata_json" in sql)
        persisted = __import__("json").loads(update_params["metadata_json"])
        self.assertEqual(
            [item["status"] for item in persisted["agent_workflow"]],
            ["pending", "complete", "complete"],
        )

    def test_final_artifact_rejects_non_active_later_pending_stage(self):
        metadata = {
            "agent_workflow": [
                {"agent": "risk_agent", "status": "pending"},
                {"agent": "builder", "status": "pending"},
            ],
            "review_packet": {},
        }
        connection = FakeConnection([(metadata,)])
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "builder", "EXEC-OUT-OF-ORDER", 1,
            _bound_artifact("builder", "Should not be accepted."), "e" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 409)
        self.assertEqual(result["status"], "final_artifact_stage_mismatch")
        self.assertEqual(result["expected_agent"], "risk_agent")

    def test_protected_artifact_binding_failure_blocks_before_transition(self):
        connection = FakeConnection([({"agent_workflow": [{"agent": "tester", "status": "active"}]},)])
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "tester", "EXEC-1", 1, {"summary": "unbound"}, "f" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 422)
        self.assertEqual(result["status"], "final_artifact_binding_invalid")
        self.assertTrue(result["rejection"]["identity"])
        self.assertTrue(result["semantic_rejection"]["identity"])
        statements = connection.cursor_instance.executed
        self.assertTrue(any("final_artifact_rejections" in sql for sql, _ in statements))
        self.assertFalse(any("agent_artifact_history" in str(params) for _, params in statements))

    def test_invalid_artifact_rejection_replay_is_idempotent(self):
        metadata = {
            "agent_workflow": [{"agent": "architect", "status": "active"}],
            "review_packet": {"review_generation": "REVIEW-1"},
        }
        first = FakeConnection([(metadata,)])
        first_result, first_status = consume_final_agent_artifact(
            "MISSION-1", "architect", "EXEC-1", 1, {"summary": "blocked"}, "a" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: first,
        )
        self.assertEqual(first_status, 422)
        persisted_rejections = __import__("json").loads(
            next(
                params for sql, params in first.cursor_instance.executed
                if "final_artifact_rejections" in sql
            )["rejections_json"]
        )
        replay_metadata = {**metadata, "final_artifact_rejections": persisted_rejections}
        replay = FakeConnection([(replay_metadata,)])
        replay_result, replay_status = consume_final_agent_artifact(
            "MISSION-1", "architect", "EXEC-1", 1, {"summary": "blocked"}, "a" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: replay,
        )
        self.assertEqual(replay_status, 422)
        self.assertTrue(replay_result["rejection_already_recorded"])
        self.assertEqual(
            replay_result["rejection"]["identity"],
            first_result["rejection"]["identity"],
        )
        self.assertFalse(any("update public.charlie_missions" in sql for sql, _ in replay.cursor_instance.executed))

    def test_wording_only_invalid_artifact_change_reuses_semantic_rejection(self):
        metadata = {
            "agent_workflow": [{"agent": "architect", "status": "active"}],
            "review_packet": {"review_generation": "REVIEW-1"},
        }
        first = FakeConnection([(metadata,)])
        first_result, _ = consume_final_agent_artifact(
            "MISSION-1", "architect", "EXEC-1", 1, {"summary": "first wording"}, "a" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: first,
        )
        persisted_rejections = __import__("json").loads(
            next(
                params for sql, params in first.cursor_instance.executed
                if "final_artifact_rejections" in sql
            )["rejections_json"]
        )
        second = FakeConnection([({**metadata, "final_artifact_rejections": persisted_rejections},)])
        second_result, second_status = consume_final_agent_artifact(
            "MISSION-1", "architect", "EXEC-2", 2, {"summary": "different wording"}, "b" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: second,
        )
        self.assertEqual(second_status, 422)
        self.assertNotEqual(
            first_result["rejection"]["identity"],
            second_result["rejection"]["identity"],
        )
        self.assertEqual(
            first_result["semantic_rejection"]["identity"],
            second_result["semantic_rejection"]["identity"],
        )
        self.assertEqual(second_result["semantic_rejection"]["observation_count"], 2)

    def test_builder_is_durable_before_tester_activation_with_parent_lineage(self):
        metadata = {"agent_workflow": [
            {"agent": "architect", "status": "complete"},
            {"agent": "builder", "status": "active"},
            {"agent": "tester", "status": "pending"},
        ], "review_packet": {}, "mission_vault": {}}
        connection = FakeConnection([(metadata,)])
        artifact = _bound_artifact("builder", parent="ARCHITECT-DURABLE-ID")
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "builder", "EXEC-2", 3, artifact, "1" * 64,
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 200)
        persisted = __import__("json").loads(next(params for sql, params in connection.cursor_instance.executed if "set metadata_json" in sql)["metadata_json"])
        self.assertEqual([row["status"] for row in persisted["agent_workflow"]], ["complete", "complete", "active"])
        stored = persisted["review_packet"]["agent_artifact_history"][-1]
        self.assertEqual(stored["attempt"], 3)
        self.assertEqual(stored["parent_artifact_id"], "ARCHITECT-DURABLE-ID")
        self.assertEqual(stored["artifact_identity"], result["claim"]["identity"])

    def test_tester_backflow_persists_rejected_artifact_before_builder_activation(self):
        metadata = {"agent_workflow": [
            {"agent": "builder", "status": "complete"},
            {"agent": "tester", "status": "active"},
            {"agent": "qa_red_team", "status": "complete"},
        ], "review_packet": {}, "mission_vault": {}}
        connection = FakeConnection([(metadata,)])
        artifact = _bound_artifact("tester", "release blocker", parent="BUILDER-DURABLE-ID")
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "tester", "EXEC-3", 2, artifact, "2" * 64,
            transition_target="builder", database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 200)
        persisted = __import__("json").loads(next(params for sql, params in connection.cursor_instance.executed if "set metadata_json" in sql)["metadata_json"])
        self.assertEqual([row["status"] for row in persisted["agent_workflow"]], ["active", "pending", "pending"])
        self.assertEqual(persisted["review_packet"]["agent_artifact_history"][-1]["artifact_identity"], result["claim"]["identity"])
        self.assertEqual(result["claim"]["transition_target"], "builder")

    def test_attempt_and_candidate_are_part_of_stable_identity(self):
        metadata = {"agent_workflow": [{"agent": "builder", "status": "active"}], "review_packet": {}, "mission_vault": {}}
        first = FakeConnection([(metadata,)])
        second = FakeConnection([(metadata,)])
        a1 = _bound_artifact("builder", revision="1" * 40)
        a2 = _bound_artifact("builder", revision="2" * 40)
        r1, _ = consume_final_agent_artifact("MISSION-1", "builder", "EXEC-4", 2, a1, "3" * 64, database_url="postgres://unit-test", connect_factory=lambda _: first)
        r2, _ = consume_final_agent_artifact("MISSION-1", "builder", "EXEC-4", 3, a2, "3" * 64, database_url="postgres://unit-test", connect_factory=lambda _: second)
        self.assertNotEqual(r1["claim"]["identity"], r2["claim"]["identity"])
        self.assertIn("2" * 40, r2["claim"]["identity"])

    def test_unknown_or_typed_classification_is_never_assumed_legacy(self):
        for metadata in (None, {"ceo_delegation": None}):
            with self.subTest(metadata=metadata):
                connection = FakeConnection([(metadata,)])
                with patch("modules.charlie.email_store.transaction",
                           side_effect=AssertionError("malformed legacy row must refuse before strict acquisition")) as strict:
                    result, status_code = consume_final_agent_artifact(
                        "MISSION-1", "builder", "EXEC-CLASSIFY", 1, _bound_artifact("builder"), "5" * 64,
                        database_url="postgres://unit-test", connect_factory=lambda _: connection)
                strict.assert_not_called()
                self.assertEqual(len(connection.cursor_instance.executed), 1)
                self.assertIn("for update", connection.cursor_instance.executed[0][0].lower())
                self.assertEqual(status_code, 503)
                self.assertFalse(result["success"])
                self.assertFalse(any("update public.charlie_missions" in sql.lower() or "insert into" in sql.lower()
                    for sql, _ in connection.cursor_instance.executed))

    def test_database_failure_cannot_transition_workflow(self):
        def broken_connect(_):
            raise RuntimeError("database unavailable")
        result, status_code = consume_final_agent_artifact(
            "MISSION-1", "builder", "EXEC-5", 1, _bound_artifact("builder"), "4" * 64,
            database_url="postgres://unit-test", connect_factory=broken_connect,
        )
        self.assertEqual(status_code, 503)
        self.assertEqual(result["status"], "final_artifact_ingestion_failed")

    def test_update_workflow_items_tolerates_unknown_agent_names(self):
        workflow = [{"agent": "planner", "status": "active", "handoff_to": "builder"}]

        updated = _update_workflow_items(
            workflow,
            "unexpected_specialist",
            "complete",
            "Completed without crashing.",
            "frontend_design_implementer",
        )

        by_agent = {item["agent"]: item for item in updated}
        self.assertEqual(by_agent["unexpected_specialist"]["status"], "complete")
        self.assertEqual(by_agent["unexpected_specialist"]["handoff_to"], "frontend_design_implementer")
        self.assertIn("frontend_design_implementer", by_agent)

    def test_update_workflow_items_adds_optional_parallel_agents_missing_from_stored_workflow(self):
        for agent in ("risk_agent", "visual_reference_interpreter"):
            with self.subTest(agent=agent):
                updated = _update_workflow_items(
                    [{"agent": "source_mapper", "status": "complete"}],
                    agent,
                    "complete",
                    "Parallel review completed.",
                    "builder",
                )

                by_agent = {item["agent"]: item for item in updated}
                self.assertEqual(by_agent[agent]["status"], "complete")
                self.assertEqual(by_agent[agent]["handoff_to"], "builder")
                self.assertIn("builder", by_agent)

    def test_update_workflow_items_enforces_single_active_stage(self):
        workflow = [
            {"agent": "technical_architect", "status": "active", "handoff_to": "builder"},
            {"agent": "builder", "status": "pending", "handoff_to": "tester"},
            {"agent": "tester", "status": "pending", "handoff_to": "qa_red_team"},
        ]

        updated = _update_workflow_items(workflow, "builder", "active", "Build resumed.", "tester")

        active = [item["agent"] for item in updated if item.get("status") == "active"]
        self.assertEqual(active, ["builder"])
        by_agent = {item["agent"]: item for item in updated}
        self.assertEqual(by_agent["technical_architect"]["status"], "pending")

    def test_update_workflow_items_complete_activates_only_handoff(self):
        workflow = [
            {"agent": "technical_architect", "status": "active", "handoff_to": "builder"},
            {"agent": "builder", "status": "active", "handoff_to": "tester"},
            {"agent": "tester", "status": "pending", "handoff_to": "qa_red_team"},
        ]

        updated = _update_workflow_items(workflow, "builder", "complete", "Build complete.", "tester")

        active = [item["agent"] for item in updated if item.get("status") == "active"]
        self.assertEqual(active, ["tester"])

    def test_return_workflow_to_stage_clears_stale_upstream_active_stages(self):
        from modules.charlie.mission_store import _return_workflow_to_stage

        workflow = [
            {"agent": "technical_architect", "status": "active", "handoff_to": "planner"},
            {"agent": "builder", "status": "active", "handoff_to": "tester"},
            {"agent": "tester", "status": "active", "handoff_to": "qa_red_team"},
            {"agent": "qa_red_team", "status": "pending", "handoff_to": "reviewer"},
        ]

        updated = _return_workflow_to_stage(workflow, "tester", "Retest packaged PR.")

        active = [item["agent"] for item in updated if item.get("status") == "active"]
        self.assertEqual(active, ["tester"])
        by_agent = {item["agent"]: item for item in updated}
        self.assertEqual(by_agent["technical_architect"]["status"], "pending")
        self.assertEqual(by_agent["builder"]["status"], "pending")
        self.assertEqual(by_agent["qa_red_team"]["status"], "pending")

    @patch("modules.charlie.mission_store.update_mission_vault")
    @patch("modules.charlie.mission_store.get_mission")
    def test_reviewer_complete_does_not_mark_pr_ready_without_review_packet(self, get_mission_mock, update_vault_mock):
        get_mission_mock.return_value = ({
            "success": True,
            "status": "ok",
            "mission": {
                "mission_id": "MISSION-1",
                "mission_type": "feature build",
                "metadata": {
                    "agent_workflow": [{"agent": "reviewer", "status": "active"}],
                    "mission_vault": {},
                    "mission_context_pack": {},
                    "review_packet": {},
                },
            },
        }, 200)
        update_vault_mock.return_value = ({"success": True, "status": "ok"}, 200)

        from modules.charlie.mission_store import update_mission_workflow_step

        result, status_code = update_mission_workflow_step("MISSION-1", "reviewer", step_status="complete")

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(update_vault_mock.call_args.kwargs.get("status"), "")

    @patch("modules.charlie.mission_store.update_mission_vault")
    @patch("modules.charlie.mission_store.get_mission")
    def test_reviewer_complete_never_marks_pr_ready_even_with_verified_review_packet(self, get_mission_mock, update_vault_mock):
        get_mission_mock.return_value = ({
            "success": True,
            "status": "ok",
            "mission": {
                "mission_id": "MISSION-1",
                "mission_type": "feature build",
                "metadata": {
                    "agent_workflow": [{"agent": "reviewer", "status": "active"}],
                    "mission_vault": {},
                    "mission_context_pack": {},
                    "review_packet": {"review_status": "ready_for_owner_review"},
                },
            },
        }, 200)
        update_vault_mock.return_value = ({"success": True, "status": "ok"}, 200)

        from modules.charlie.mission_store import update_mission_workflow_step

        result, status_code = update_mission_workflow_step("MISSION-1", "reviewer", step_status="complete")

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(update_vault_mock.call_args.kwargs.get("status"), "")

    def test_send_back_target_can_append_valid_missing_agent(self):
        workflow = [
            {"agent": "idea_expander", "status": "complete", "handoff_to": "source_mapper"},
            {"agent": "source_mapper", "status": "complete", "handoff_to": "risk_agent"},
        ]

        target = _normalize_review_send_back_stage("builder", workflow)
        updated = _return_workflow_to_stage(workflow, target, "Build the risk mitigation.")

        by_agent = {item["agent"]: item for item in updated}
        self.assertEqual(target, "builder")
        self.assertEqual(by_agent["builder"]["status"], "active")
        self.assertEqual(by_agent["builder"]["findings"], "Build the risk mitigation.")

    def test_record_mission_requires_database_configuration(self):
        result, status_code = record_mission({"raw_text": "Build CHARLIE mission queue"}, database_url="")

        self.assertEqual(status_code, 503)
        self.assertFalse(result["stored"])
        self.assertEqual(result["status"], "not_configured")

    def test_record_mission_writes_mission_and_event_with_fake_connection(self):
        connection = FakeConnection()

        result, status_code = record_mission(
            {"raw_text": "Build CHARLIE mission queue", "urgency": "P1"},
            source_context={"source": "telegram", "telegram_user_id": "12345", "telegram_chat_id": "67890"},
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 201)
        self.assertTrue(result["stored"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(connection.cursor_instance.executed), 5)
        self.assertIn("pg_advisory_xact_lock", connection.cursor_instance.executed[0][0])
        mission_params = next(params for sql, params in connection.cursor_instance.executed
            if "insert into public.charlie_missions" in sql)
        self.assertEqual(mission_params["raw_text"], "Build CHARLIE mission queue")
        self.assertEqual(mission_params["telegram_user_id"], "12345")
        self.assertEqual(mission_params["urgency"], "P1")
        self.assertIn("mission_vault", mission_params["metadata_json"])
        self.assertIn("agent_workflow", mission_params["metadata_json"])
        self.assertIn("mission_context_pack", mission_params["metadata_json"])
        self.assertIn("intake_quality", mission_params["metadata_json"])

    def test_production_shaped_t0_persists_bound_packet_and_short_workflow(self):
        connection = FakeConnection()
        result, status_code = record_mission(
            {
                "mission_id": "CHARLIE-MISSION-7001CE3566B4A171-REGRESSION",
                "title": "Read-only inventory of CORE adaptive orchestration documentation",
                "mission_type": "read-only audit",
                "approval_level": "LEVEL 1",
                "raw_text": (
                    "Perform a read-only inventory and report of "
                    "docs/00-start-here/CHARLIE_CORE_AGENT_RUNNER_V2.md. Inspect only. "
                    "Do not edit files, write the repository, invoke product routes, "
                    "contact customers, perform business actions, deploy, publish, "
                    "migrate, or control hardware. Report the documented adaptive "
                    "orchestration tier and authority boundary with source evidence."
                ),
                "acceptance_criteria": [
                    "Persist T0 orchestration generation",
                    "Select one source/domain agent",
                    "No Builder or repository writer",
                    "Produce a durable read-only artifact with source evidence",
                ],
                "forbidden_actions": [
                    "repository mutation",
                    "deployment",
                    "publication",
                    "migration",
                    "hardware control",
                ],
            },
            source_context={"source": "owner_controlled_canary"},
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 201)
        self.assertTrue(result["stored"])
        insert = next(
            params
            for sql, params in connection.cursor_instance.executed
            if "insert into public.charlie_missions" in sql
        )
        import json
        metadata = json.loads(insert["metadata_json"])
        self.assertEqual(metadata["orchestration"]["tier"], "T0")
        self.assertEqual(
            [row["agent"] for row in metadata["orchestration"]["selected_agents"]],
            ["source_mapper"],
        )
        self.assertEqual(
            [row["agent"] for row in metadata["agent_workflow"]],
            ["source_mapper"],
        )
        self.assertTrue(metadata["orchestration_binding"]["validated"])
        self.assertFalse(metadata["intake"]["requires_builder"])
        created_event = json.loads(connection.cursor_instance.executed[-1][1]["metadata_json"])
        self.assertEqual(
            created_event["orchestration_generation"],
            metadata["orchestration"]["generation_identity"],
        )
        self.assertEqual(
            created_event["orchestration_binding_identity"],
            metadata["orchestration_binding"]["identity"],
        )

    def test_creation_fails_closed_when_packet_reread_loses_binding(self):
        connection = FakeConnection()
        connection.cursor_instance = CorruptOrchestrationCursor([])
        result, status_code = record_mission(
            {
                "mission_id": "MISSING-PACKET",
                "mission_type": "read-only audit",
                "raw_text": "Read-only inventory of one bounded documentation source.",
            },
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 503)
        self.assertFalse(result["stored"])
        self.assertEqual(result["status"], "mission_write_failed")
        self.assertFalse(
            any(
                "insert into public.charlie_mission_events" in sql
                for sql, _params in connection.cursor_instance.executed
            )
        )

    def test_record_mission_rejects_placeholder_relay_noise(self):
        result, status_code = record_mission(
            {"title": "Build CHARLIE Relay", "raw_text": "Build CHARLIE Relay"},
            database_url="postgres://unit-test",
            connect_factory=lambda _: FakeConnection(),
        )

        self.assertEqual(status_code, 400)
        self.assertFalse(result["stored"])
        self.assertEqual(result["status"], "mission_intake_too_vague")
        self.assertEqual(result["reason"], "placeholder_charlie_relay_title_without_specific_goal")

    def test_mission_queue_class_detects_system_test_from_raw_text(self):
        queue_class = _mission_queue_class(
            "CHARLIE queue check",
            "Validation mission smoke test for the local runner queue.",
        )

        self.assertEqual(queue_class, "system_test")

    def test_mission_queue_class_keeps_real_owner_work_with_test_plan_wording(self):
        queue_class = _mission_queue_class(
            "Improve CHARLIE queue filters",
            "Build better owner mission filters and include focused tests for the change.",
        )

        self.assertEqual(queue_class, "owner_work")

    def test_mission_queue_class_respects_existing_metadata_queue_class(self):
        queue_class = _mission_queue_class(
            "CHARLIE queue check",
            "Validation mission smoke test for the local runner queue.",
            {"intake_quality": {"queue_class": "owner_work"}},
        )

        self.assertEqual(queue_class, "owner_work")

    def test_record_mission_reuses_current_contract_duplicate(self):
        mission = {"title": "Build clearer queue", "raw_text": "Build clearer queue"}
        metadata = _mission_metadata(
            mission["raw_text"], mission, {"source": "test"}, {}
        )
        duplicate_row = (
            "MISSION-1", "new", "Build clearer queue", "Build clearer queue", metadata,
        )
        connection = FakeConnection([duplicate_row])

        result, status_code = record_mission(
            mission,
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        self.assertFalse(result["stored"])
        self.assertEqual(result["status"], "duplicate_open_mission")
        self.assertEqual(result["mission_id"], "MISSION-1")

    def test_packetless_legacy_duplicate_creates_current_contract_replacement(self):
        legacy_metadata = {"historical_evidence": {"preserved": True}}
        duplicate_row = (
            "LEGACY-1", "in_progress", "Read-only inventory",
            "Read-only inventory of one bounded CORE document.", legacy_metadata,
        )
        connection = FakeConnection([duplicate_row])
        with patch.dict(
            "os.environ",
            {"CORE_SOURCE_COMMIT": "a" * 40},
            clear=False,
        ):
            result, status_code = record_mission(
                {
                    "title": "Read-only inventory",
                    "raw_text": "Read-only inventory of one bounded CORE document.",
                    "mission_type": "read-only audit",
                },
                source_context={"source": "test"},
                database_url="postgres://unit-test",
                connect_factory=lambda _: connection,
            )

        self.assertEqual(status_code, 201, result)
        self.assertEqual(result["status"], "legacy_duplicate_replacement_created")
        self.assertEqual(result["supersedes_mission_id"], "LEGACY-1")
        self.assertTrue(result["mission_id"].startswith("CHARLIE-REPLACEMENT-"))
        replacement = connection.cursor_instance.inserted_metadata
        self.assertEqual(
            replacement["supersession"]["reason"],
            "legacy_duplicate_not_reusable",
        )
        self.assertEqual(
            replacement["mission_family"]["parent_mission_id"],
            "LEGACY-1",
        )
        self.assertEqual(replacement["orchestration"]["tier"], "T0")
        self.assertEqual(
            [row["agent"] for row in replacement["orchestration"]["selected_agents"]],
            ["source_mapper"],
        )
        self.assertEqual(
            replacement["orchestration"]["selected_agents"][0]["allowed_mutations"],
            [],
        )
        self.assertEqual(legacy_metadata, {"historical_evidence": {"preserved": True}})

    def test_active_leased_legacy_duplicate_cannot_be_superseded(self):
        duplicate_row = (
            "LEGACY-ACTIVE", "in_progress", "Read-only inventory",
            "Read-only inventory of one bounded CORE document.",
            {
                "execution_lease": {
                    "lease_id": "LEASE-1",
                    "expires_at": (
                        datetime.now(timezone.utc) + timedelta(minutes=10)
                    ).isoformat(),
                }
            },
        )
        connection = FakeConnection([duplicate_row])
        result, status_code = record_mission(
            {
                "title": "Read-only inventory",
                "raw_text": "Read-only inventory of one bounded CORE document.",
                "mission_type": "read-only audit",
            },
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 409)
        self.assertEqual(result["status"], "legacy_duplicate_active_not_superseded")
        self.assertFalse(any(
            "insert into public.charlie_missions" in sql
            for sql, _ in connection.cursor_instance.executed
        ))

    def test_replacement_insert_failure_fails_closed(self):
        duplicate_row = (
            "LEGACY-FAIL", "in_progress", "Read-only inventory",
            "Read-only inventory of one bounded CORE document.", {},
        )
        connection = FakeConnection([duplicate_row])
        connection.cursor_instance = MissionInsertFailingCursor([duplicate_row])
        with patch.dict("os.environ", {"CORE_SOURCE_COMMIT": "b" * 40}, clear=False):
            result, status_code = record_mission(
                {
                    "title": "Read-only inventory",
                    "raw_text": "Read-only inventory of one bounded CORE document.",
                    "mission_type": "read-only audit",
                },
                database_url="postgres://unit-test",
                connect_factory=lambda _: connection,
            )
        self.assertEqual(status_code, 503)
        self.assertEqual(result["status"], "mission_write_failed")
        self.assertEqual(result["error_type"], "RuntimeError")

    def test_record_mission_returns_existing_result_on_atomic_id_conflict(self):
        connection = FakeConnection()
        connection.cursor_instance = ConflictCursor([])
        result, status_code = record_mission(
            {"mission_id": "BEACON-FOLLOWUP-1", "title": "Reduce repeated campaign weakness", "raw_text": "Reduce repeated campaign weakness using compatible evidence."},
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 200)
        self.assertFalse(result["stored"])
        self.assertEqual(result["status"], "duplicate_open_mission")
        self.assertEqual(result["mission_id"], "BEACON-FOLLOWUP-1")
        insert_sql = next(sql for sql, _params in connection.cursor_instance.executed
            if "insert into public.charlie_missions" in sql)
        self.assertIn("on conflict (mission_id) do nothing", insert_sql)
        self.assertIn("returning mission_id", insert_sql)

    def test_agent_sequence_for_agent_build_adds_specialists_and_qa(self):
        sequence = agent_sequence_for_mission("agent build")

        self.assertEqual(sequence[:3], ["idea_expander", "source_mapper", "product_architect"])
        self.assertIn("qa_red_team", sequence)
        self.assertIn("evidence_reviewer", sequence)
        self.assertEqual(sequence[-1], "publisher")

    def test_agent_sequence_uses_raw_text_to_route_ui_system_improvement(self):
        sequence = agent_sequence_for_mission(
            "system improvement",
            "Rebuild the CHARLIE CORE dashboard command center UI from the attached screenshot.",
        )

        self.assertIn("visual_reference_interpreter", sequence)
        self.assertIn("creative_ui_designer", sequence)
        self.assertIn("ux_interaction_designer", sequence)
        self.assertIn("frontend_design_implementer", sequence)
        self.assertIn("visual_qa_reviewer", sequence)
        self.assertLess(sequence.index("visual_reference_interpreter"), sequence.index("frontend_design_implementer"))

    def test_agent_sequence_respects_explicit_no_ui_system_improvement(self):
        sequence = agent_sequence_for_mission(
            "system improvement",
            "Run a no UI owner review packet persistence canary. Do not change UI or product behavior.",
        )

        self.assertNotIn("visual_reference_interpreter", sequence)
        self.assertNotIn("creative_ui_designer", sequence)
        self.assertNotIn("ux_interaction_designer", sequence)
        self.assertNotIn("frontend_design_implementer", sequence)
        self.assertIn("risk_agent", sequence)
        self.assertIn("technical_architect", sequence)

    def test_list_missions_maps_rows(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "new", "telegram", "12345", "67890",
            "Build queue", "Build queue", "P1", "feature build", "LEVEL 3",
            "", "", "codex_chat_updated", {"owner": "masked"}, now, now,
        )

        result, status_code = list_missions(
            limit=1,
            database_url="postgres://unit-test",
            connect_factory=lambda _: FakeConnection([row]),
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(result["missions"][0]["mission_id"], "MISSION-1")
        self.assertEqual(result["missions"][0]["metadata"], {"owner": "masked"})
        self.assertEqual(result["missions"][0]["vault"], {})
        self.assertEqual(result["missions"][0]["agent_workflow"], [])
        self.assertEqual(result["missions"][0]["queue_priority"], 100)
        self.assertEqual(result["missions"][0]["queue_class"], "owner_work")

    def test_list_missions_orders_status_queue_by_priority(self):
        connection = FakeConnection([])

        result, status_code = list_missions(
            status="approved",
            limit=10,
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        sql = connection.cursor_instance.executed[0][0]
        self.assertIn("metadata_json->'queue'->>'priority'", sql)
        self.assertIn("created_at asc", sql)
        self.assertIn("mission_id asc", sql)
        self.assertEqual(result["missions"], [])

    def test_list_missions_owner_queue_filters_active_owner_work_statuses(self):
        connection = FakeConnection([])

        result, status_code = list_missions(
            status="owner_queue",
            limit=30,
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        sql, params = connection.cursor_instance.executed[0]
        self.assertIn("status = any(%(owner_queue_statuses)s)", sql)
        self.assertIn("metadata_json->'intake_quality'->>'queue_class'", sql)
        self.assertIn("owner_work", sql)
        self.assertIn("when 'in_progress' then 0", sql)
        self.assertIn("when 'paused' then 2", sql)
        self.assertLess(sql.index("when 'paused' then 2"), sql.index("when 'new' then 7"))
        self.assertIn("metadata_json->'queue'->>'priority'", sql)
        self.assertIn("created_at asc", sql)
        self.assertEqual(params["owner_queue_statuses"], [
            "in_progress",
            "release_in_progress",
            "paused",
            "pr_ready",
            "blocked",
            "release_approved",
            "approved",
            "new",
        ])
        self.assertNotIn("done", params["owner_queue_statuses"])
        self.assertNotIn("rejected", params["owner_queue_statuses"])
        self.assertEqual(result["missions"], [])

    def test_mission_control_snapshot_reuses_one_connection_for_queue_and_counts(self):
        projected = {"mission_control_projection": {"latest_event_id": "EVENT-1",
            "real_life_state": "working", "owner_action": "NONE"}}
        mission_row = (
            "MISSION-1", "in_progress", "control_tower", "", "", "Current mission",
            "Current mission", "P1", "defect", "LEVEL 3", "Continue", "", "", projected, None, None,
        )
        connection = FakeConnection()
        connection.cursor_instance = SequencedCursor([[mission_row]])
        connects = []

        result, status_code = mission_control_snapshot(
            limit=100,
            database_url="postgres://unit-test",
            connect_factory=lambda url: connects.append(url) or connection,
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(connects, ["postgres://unit-test"])
        self.assertEqual(result["counts"], {"in_progress": 1})
        self.assertEqual(result["missions"][0]["mission_id"], "MISSION-1")
        self.assertEqual(len(connection.cursor_instance.executed), 1)
        self.assertIn("with eligible_mission_ids as materialized",
                      connection.cursor_instance.executed[0][0])
        self.assertIn("metadata_json->'intake_quality'->>'queue_class'", connection.cursor_instance.executed[0][0])
        self.assertNotIn("group by status", connection.cursor_instance.executed[0][0])

    def test_list_owner_work_missions_filters_one_status_in_sql(self):
        connection = FakeConnection([])

        result, status_code = list_owner_work_missions(
            "approved",
            limit=20,
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        sql, params = connection.cursor_instance.executed[0]
        self.assertIn("where status = %(status)s", sql)
        self.assertIn("metadata_json->'intake_quality'->>'queue_class'", sql)
        self.assertIn("owner_work", sql)
        self.assertIn("current_contract_replacement", sql)
        self.assertIn("supersedes_mission_id", sql)
        self.assertIn("charlie_owner_execution_hold_events", sql)
        self.assertIn("hold_released", sql)
        self.assertIn("not exists", sql.lower())
        self.assertIn("metadata_json->'queue'->>'priority'", sql)
        self.assertEqual(params["status"], "approved")
        self.assertEqual(params["limit"], 20)
        self.assertEqual(result["missions"], [])

    def test_execution_list_can_exclude_active_owner_holds(self):
        connection = FakeConnection([])
        result, status_code = list_missions(
            status="approved",
            exclude_execution_held=True,
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 200)
        sql = connection.cursor_instance.executed[0][0]
        self.assertIn("charlie_owner_execution_hold_events", sql)
        self.assertIn("release_of_event_id", sql)
        self.assertEqual(result["missions"], [])

    def test_execution_list_can_exclude_durably_superseded_legacy_rows(self):
        connection = FakeConnection([])

        result, status_code = list_missions(
            status="in_progress",
            exclude_superseded=True,
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        sql = connection.cursor_instance.executed[0][0]
        self.assertIn("current_contract_replacement", sql)
        self.assertIn("orchestration_binding", sql)
        self.assertIn("generation_identity", sql)
        self.assertEqual(result["missions"], [])

    def test_list_missions_keeps_recent_order_without_status_filter(self):
        connection = FakeConnection([])

        list_missions(
            limit=10,
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        sql = connection.cursor_instance.executed[0][0]
        self.assertIn("order by created_at desc", sql)
        self.assertNotIn("metadata_json->'queue'->>'priority'", sql)

    def test_record_mission_event_rejects_unknown_event_type(self):
        result, status_code = record_mission_event("MISSION-1", "execute_shell", database_url="")

        self.assertEqual(status_code, 400)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "invalid_event_type")

    def test_get_mission_returns_single_record(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "approved", "telegram", "12345", "67890",
            "Build queue", "Build queue", "P1", "feature build", "LEVEL 3",
            "", "Owner approved.", "codex_chat_updated", {}, now, now,
        )

        result, status_code = get_mission(
            "MISSION-1",
            database_url="postgres://unit-test",
            connect_factory=lambda _: FakeConnection([row]),
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(result["mission"]["status"], "approved")
        self.assertEqual(result["mission"]["owner_decision"], "Owner approved.")

    def test_update_mission_status_records_event(self):
        connection = FakeConnection([("MISSION-1",)])
        read_connection = FakeConnection([_canonical_mission_read_row({})])
        connections = iter((read_connection, connection))

        result, status_code = update_mission_status(
            "MISSION-1",
            "approved",
            owner_decision="Owner approved.",
            event_type="approval_decision",
            database_url="postgres://unit-test",
            connect_factory=lambda _: next(connections),
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(len(read_connection.cursor_instance.executed), 1)
        self.assertIn("select mission_id, status, source", read_connection.cursor_instance.executed[0][0])
        self.assertTrue(result["success"])
        self.assertEqual(result["mission_status"], "approved")
        self.assertEqual(len(connection.cursor_instance.executed), 2)
        update_params = connection.cursor_instance.executed[0][1]
        self.assertEqual(update_params["status"], "approved")
        self.assertEqual(update_params["owner_decision"], "Owner approved.")

    def test_update_mission_status_expected_status_claim_lost(self):
        connection = FakeConnection([])

        result, status_code = update_mission_status(
            "MISSION-1",
            "in_progress",
            expected_status="approved",
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 409)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "status_claim_lost")
        update_sql, update_params = next(
            item for item in connection.cursor_instance.executed
            if "update public.charlie_missions" in item[0]
        )
        self.assertIn("and status = %(expected_status)s", update_sql)
        self.assertEqual(update_params["expected_status"], "approved")

    def test_update_mission_status_can_update_approval_level(self):
        connection = FakeConnection([("MISSION-1",)])
        read_connection = FakeConnection([_canonical_mission_read_row({})])
        connections = iter((read_connection, connection))

        result, status_code = update_mission_status(
            "MISSION-1",
            "approved",
            owner_decision="Owner approved code build.",
            approval_level="level3",
            event_type="approval_decision",
            database_url="postgres://unit-test",
            connect_factory=lambda _: next(connections),
        )

        self.assertEqual(status_code, 200)
        self.assertEqual(len(read_connection.cursor_instance.executed), 1)
        self.assertIn("select mission_id, status, source", read_connection.cursor_instance.executed[0][0])
        self.assertTrue(result["success"])
        self.assertEqual(result["approval_level"], "LEVEL 3")
        update_sql, update_params = connection.cursor_instance.executed[0]
        self.assertIn("approval_level = %(approval_level)s", update_sql)
        self.assertEqual(update_params["approval_level"], "LEVEL 3")

    def test_normalize_approval_level_accepts_short_forms(self):
        self.assertEqual(normalize_approval_level("level4"), "LEVEL 4")
        self.assertEqual(normalize_approval_level("4"), "LEVEL 4")
        self.assertEqual(normalize_approval_level("LEVEL-3"), "LEVEL 3")

    def test_update_mission_status_rejects_unknown_approval_level(self):
        result, status_code = update_mission_status(
            "MISSION-1",
            "approved",
            approval_level="execute",
            database_url="postgres://unit-test",
            connect_factory=lambda _: FakeConnection([("MISSION-1",)]),
        )

        self.assertEqual(status_code, 400)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "invalid_approval_level")

    def test_update_mission_status_rejects_unknown_status(self):
        result, status_code = update_mission_status("MISSION-1", "execute_shell", database_url="")

        self.assertEqual(status_code, 400)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "invalid_mission_status")

    def test_update_mission_queue_priority_records_metadata_and_event(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "approved", "telegram", "12345", "67890",
            "Build queue", "Build queue", "P1", "feature build", "LEVEL 3",
            "", "", "", {"queue": {"priority": 50}}, now, now,
        )
        read_connection = FakeConnection([row])
        update_connection = FakeConnection([("MISSION-1",)])
        connections = [read_connection, update_connection]

        result, status_code = update_mission_queue_priority(
            "MISSION-1",
            10,
            database_url="postgres://unit-test",
            connect_factory=lambda _: connections.pop(0),
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(result["queue_priority"], 10)
        self.assertEqual(len(update_connection.cursor_instance.executed), 2)
        update_sql, update_params = update_connection.cursor_instance.executed[0]
        self.assertIn("metadata_json", update_sql)
        self.assertIn('"priority": 10', update_params["metadata_json"])

    def test_update_mission_queue_priority_rejects_invalid_priority(self):
        result, status_code = update_mission_queue_priority(
            "MISSION-1",
            0,
            database_url="postgres://unit-test",
            connect_factory=lambda _: FakeConnection([("MISSION-1",)]),
        )

        self.assertEqual(status_code, 400)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "invalid_queue_priority")

    def test_update_mission_vault_merges_metadata_and_records_event(self):
        connection = FakeConnection([("MISSION-1",)])

        result, status_code = update_mission_vault(
            "MISSION-1",
            {
                "mission_vault": {"mission_stage": "planned"},
                "agent_workflow": [{"agent": "planner", "status": "complete"}],
            },
            status="planned",
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(result["mission_status"], "planned")
        self.assertEqual(len(connection.cursor_instance.executed), 2)
        update_sql, update_params = connection.cursor_instance.executed[0]
        self.assertIn("metadata_json", update_sql)
        self.assertIn("status = %(status)s", update_sql)
        self.assertIn('"mission_stage": "planned"', update_params["metadata_json"])

    def test_update_mission_vault_writes_agent_execution_to_normalized_vault(self):
        connection = FakeConnection([("MISSION-1",)])

        result, status_code = update_mission_vault(
            "MISSION-1",
            {
                "agent_execution": {
                    "execution_id": "EXEC-1",
                    "stages": [{"agent": "builder", "status": "complete", "attempt": 1}],
                },
            },
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        normalized = result["normalized_vault_writes"]
        self.assertEqual(normalized[0]["target"], "agent_run")
        self.assertTrue(normalized[0]["success"])
        self.assertTrue(any("charlie_agent_runs" in sql for sql, _params in connection.cursor_instance.executed))

    def test_update_mission_vault_expected_status_is_compare_and_set(self):
        connection = FakeConnection([])
        result, status_code = update_mission_vault(
            "MISSION-1", {"mission_coordinator": {"child_mission_ids": ["CHILD-1"]}},
            status="paused", expected_status="in_progress",
            database_url="postgres://unit-test", connect_factory=lambda _: connection,
        )
        self.assertEqual(status_code, 409)
        self.assertEqual(result["status"], "status_claim_lost")
        sql, params = connection.cursor_instance.executed[0]
        self.assertIn("status = %(expected_status)s", sql)
        self.assertEqual(params["expected_status"], "in_progress")

    def test_update_mission_vault_reports_normalized_write_error_detail(self):
        class FailingConnection(FakeConnection):
            def __init__(self):
                super().__init__([("MISSION-1",)])
                self.cursor_instance = FailingCursor([("MISSION-1",)])

        connection = FailingConnection()

        result, status_code = update_mission_vault(
            "MISSION-1",
            {
                "agent_execution": {
                    "execution_id": "EXEC-1",
                    "stages": [{"agent": "builder", "status": "complete", "attempt": 1}],
                },
            },
            database_url="postgres://unit-test",
            connect_factory=lambda _: connection,
        )

        self.assertEqual(status_code, 200)
        normalized = result["normalized_vault_writes"]
        self.assertFalse(normalized[0]["success"])
        self.assertEqual(normalized[0]["error_type"], "RuntimeError")
        self.assertIn("column agent does not exist", normalized[0]["error_message"])

    def test_vault_write_services_support_legacy_v1_columns(self):
        handoff_connection = FakeConnection([
            ("handoff_id",),
            ("mission_id",),
            ("from_agent",),
            ("to_agent",),
            ("status",),
            ("summary",),
            ("risks",),
            ("tests",),
            ("changed_files",),
            ("quality_gate_json",),
            ("report_json",),
            ("created_at",),
        ])
        handoff_result, handoff_status = vault_store.write_handoff_report(
            {
                "mission_id": "MISSION-1",
                "agent": "tester",
                "handoff_to": "reviewer",
                "summary": "Tests passed.",
                "status": "pass",
            },
            database_url="postgres://unit-test",
            connect_factory=lambda _: handoff_connection,
        )

        self.assertEqual(handoff_status, 200)
        self.assertTrue(handoff_result["success"])
        handoff_sql = handoff_connection.cursor_instance.executed[-1][0]
        self.assertIn("from_agent", handoff_sql)
        self.assertNotIn(" agent,", handoff_sql)

        gate_connection = FakeConnection([
            ("gate_id",),
            ("mission_id",),
            ("agent_name",),
            ("gate_name",),
            ("status",),
            ("reason",),
            ("evidence_json",),
            ("checked_at",),
        ])
        gate_result, gate_status = vault_store.write_quality_gate(
            "MISSION-1",
            "tester",
            "passed",
            reason="Tests passed.",
            database_url="postgres://unit-test",
            connect_factory=lambda _: gate_connection,
        )

        self.assertEqual(gate_status, 200)
        self.assertTrue(gate_result["success"])
        gate_sql = gate_connection.cursor_instance.executed[-1][0]
        self.assertIn("agent_name", gate_sql)
        self.assertIn("checked_at", gate_sql)

    def test_update_mission_vault_requires_metadata(self):
        result, status_code = update_mission_vault(
            "MISSION-1",
            [],
            database_url="postgres://unit-test",
            connect_factory=lambda _: FakeConnection([("MISSION-1",)]),
        )

        self.assertEqual(status_code, 400)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "mission_vault_metadata_required")

    def test_update_mission_workflow_step_records_handoff_context(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "approved", "telegram", "12345", "67890",
            "Build queue", "Build queue", "P1", "feature build", "LEVEL 3",
            "", "", "", {
                "mission_vault": {"mission_stage": "intake"},
                "agent_workflow": [
                    {"agent": "planner", "status": "pending", "purpose": "Scope", "handoff_to": "architect"},
                    {"agent": "architect", "status": "pending", "purpose": "Design", "handoff_to": "builder"},
                ],
                "mission_context_pack": {"version": "charlie_context_pack_v1"},
            }, now, now,
        )
        read_connection = FakeConnection([row])
        update_connection = FakeConnection([("MISSION-1",)])
        connections = [read_connection, update_connection]

        def factory(_):
            return connections.pop(0)

        from modules.charlie.mission_store import update_mission_workflow_step

        result, status_code = update_mission_workflow_step(
            "MISSION-1",
            "planner",
            findings="Scoped for SAM money path.",
            database_url="postgres://unit-test",
            connect_factory=factory,
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        update_sql, update_params = update_connection.cursor_instance.executed[0]
        self.assertIn("metadata_json", update_sql)
        self.assertIn('"planner", "status": "complete"', update_params["metadata_json"])
        self.assertIn('"architect", "status": "active"', update_params["metadata_json"])
        self.assertIn("Scoped for SAM money path", update_params["metadata_json"])

    def test_update_mission_workflow_step_adds_missing_specialist_agent(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "approved", "telegram", "12345", "67890",
            "Build UI", "Build UI", "P1", "feature build", "LEVEL 3",
            "", "", "", {
                "mission_vault": {"mission_stage": "intake"},
                "agent_workflow": [
                    {"agent": "planner", "status": "pending", "purpose": "Scope", "handoff_to": "architect"},
                    {"agent": "architect", "status": "pending", "purpose": "Design", "handoff_to": "builder"},
                ],
                "mission_context_pack": {"version": "charlie_context_pack_v1"},
            }, now, now,
        )
        read_connection = FakeConnection([row])
        update_connection = FakeConnection([("MISSION-1",)])
        connections = [read_connection, update_connection]

        def factory(_):
            return connections.pop(0)

        from modules.charlie.mission_store import update_mission_workflow_step

        result, status_code = update_mission_workflow_step(
            "MISSION-1",
            "visual_reference_interpreter",
            step_status="active",
            findings="Mapped owner reference media.",
            next_agent="creative_ui_designer",
            database_url="postgres://unit-test",
            connect_factory=factory,
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        _update_sql, update_params = update_connection.cursor_instance.executed[0]
        self.assertIn('"visual_reference_interpreter", "status": "active"', update_params["metadata_json"])
        self.assertIn('"creative_ui_designer", "status": "pending"', update_params["metadata_json"])
        self.assertIn("Mapped owner reference media", update_params["metadata_json"])

    def test_update_workflow_items_allows_next_agent_without_current_agent(self):
        workflow = [{"agent": "builder", "status": "pending", "handoff_to": "tester"}]
        updated = _update_workflow_items(
            workflow, "", "pending", "", "visual_reference_interpreter"
        )
        self.assertEqual(
            [item["agent"] for item in updated],
            ["builder", "visual_reference_interpreter"],
        )

    def test_update_mission_workflow_step_records_blocked_agent_stage(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "approved", "telegram", "12345", "67890",
            "Build queue", "Build queue", "P1", "feature build", "LEVEL 3",
            "", "", "", {
                "mission_vault": {"mission_stage": "intake"},
                "agent_workflow": [
                    {"agent": "builder", "status": "active", "purpose": "Build", "handoff_to": "tester"},
                    {"agent": "tester", "status": "pending", "purpose": "Test", "handoff_to": "reviewer"},
                ],
                "mission_context_pack": {"version": "charlie_context_pack_v1"},
            }, now, now,
        )
        read_connection = FakeConnection([row])
        update_connection = FakeConnection([("MISSION-1",)])
        connections = [read_connection, update_connection]

        def factory(_):
            return connections.pop(0)

        from modules.charlie.mission_store import update_mission_workflow_step

        result, status_code = update_mission_workflow_step(
            "MISSION-1",
            "builder",
            step_status="blocked",
            findings="Final artifact missing.",
            database_url="postgres://unit-test",
            connect_factory=factory,
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        _update_sql, update_params = update_connection.cursor_instance.executed[0]
        self.assertIn('"mission_stage": "blocked_at_builder"', update_params["metadata_json"])
        self.assertIn('"builder", "status": "blocked"', update_params["metadata_json"])

    def test_build_mission_review_packet_collects_stage_8_evidence(self):
        packet = build_mission_review_packet({
            "mission_id": "MISSION-1",
            "status": "pr_ready",
            "title": "Review SAM workflow",
            "raw_text": "Fix SAM handoff.",
            "approval_level": "LEVEL 3",
            "vault": {"desired_outcome": "SAM handoff works.", "test_plan": ["python -m unittest tests.test_sam"]},
            "agent_workflow": [{"agent": "tester", "status": "complete", "findings": "Tests passed."}],
            "metadata": {
                "review_packet": {
                    "changed_files": ["modules/sam.py"],
                    "test_evidence": ["python -m unittest tests.test_sam: passed"],
                    "local_preview": {"url": "http://127.0.0.1:5000/sales/meat-leads"},
                    "visual_review": {
                        "contract": "charlie_visual_review_v1",
                        "ui_related": True,
                        "status": "captured",
                        "media": [{"label": "SAM view", "reference": "/api/charlie/build-relay/review-media/MISSION-1/sam.png", "media_type": "image"}],
                    },
                    "qa_evidence": ["QA passed."],
                    "handoff_reports": {"qa_red_team": {"summary": "QA passed."}},
                },
            },
        })

        self.assertTrue(packet["can_approve_final_release"])
        self.assertIn("tester: Tests passed.", packet["findings"])
        self.assertEqual(packet["changed_files"], ["modules/sam.py"])
        self.assertEqual(packet["qa_evidence"], ["QA passed."])
        self.assertIn("qa_red_team", packet["handoff_reports"])
        self.assertEqual(packet["local_preview"]["url"], "http://127.0.0.1:5000/sales/meat-leads")
        self.assertTrue(packet["visual_review"]["ui_related"])
        self.assertEqual(packet["visual_review"]["media"][0]["label"], "SAM view")
        self.assertIn("Dashboard review decisions update mission state only", packet["execution_boundary"])

    def test_record_mission_review_decision_final_approval_sets_release_approved_level_4(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "pr_ready", "telegram", "12345", "67890",
            "Build review gate", "Build review gate", "P1", "feature build", "LEVEL 3",
            "", "", "", {
                "review_packet": {
                    "summary": "Ready",
                    "test_evidence": ["Focused tests passed."],
                    "review_generation": "EXEC-1:abc123",
                    "visual_review": {
                        "ui_related": True,
                        "cleanup": {"required": True, "status": "pending_owner_decision", "local_path": ".charlie_runner/review_media/MISSION-1"},
                    },
                },
            }, now, now,
        )
        read_connection = FakeConnection([row])
        update_connection = FakeConnection([("MISSION-1",)])
        connections = [read_connection, update_connection]

        result, status_code = record_mission_review_decision(
            "MISSION-1",
            "approve_final_release",
            comments="Looks good.",
            database_url="postgres://unit-test",
            connect_factory=lambda _: connections.pop(0),
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(result["mission_status"], "release_approved")
        self.assertEqual(result["approval_level"], "LEVEL 4")
        update_sql, update_params = update_connection.cursor_instance.executed[0]
        self.assertIn("metadata_json", update_sql)
        self.assertEqual(update_params["status"], "release_approved")
        self.assertEqual(update_params["approval_level"], "LEVEL 4")
        self.assertIn("approve_final_release", update_params["metadata_json"])
        self.assertIn("cleanup_requested", update_params["metadata_json"])
        self.assertIn("review_generation", update_sql)

    def test_final_approval_allows_pr_release_while_migration_application_stays_gated(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "pr_ready", "telegram", "12345", "67890",
            "Migration mission", "Migration mission", "P1", "feature build", "LEVEL 3",
            "", "", "", {
                "review_packet": {
                    "summary": "Code complete.",
                    "changed_files": ["supabase/migrations/202607160001_example.sql"],
                    "test_evidence": ["Focused tests passed."],
                    "review_generation": "EXEC-1:abc123",
                },
            }, now, now,
        )
        read_connection = FakeConnection([row])
        update_connection = FakeConnection([("MISSION-1",)])
        connections = [read_connection, update_connection]
        result, status_code = record_mission_review_decision(
            "MISSION-1",
            "approve_final_release",
            database_url="postgres://unit-test",
            connect_factory=lambda _: connections.pop(0),
        )
        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(result["mission_status"], "release_approved")
        update_sql, update_params = update_connection.cursor_instance.executed[0]
        self.assertEqual(update_params["status"], "release_approved")
        self.assertNotIn("migration_owner_approved", update_params["metadata_json"])

    def test_record_mission_review_decision_send_back_keeps_comments_for_next_runner_pickup(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "pr_ready", "telegram", "12345", "67890",
            "Build review gate", "Build review gate", "P1", "feature build", "LEVEL 3",
            "", "", "", {
                "agent_workflow": [{"agent": "builder", "status": "complete"}],
                "mission_vault": {"mission_stage": "review_ready"},
            }, now, now,
        )
        read_connection = FakeConnection([row])
        update_connection = FakeConnection([("MISSION-1",)])
        connections = [read_connection, update_connection]

        result, status_code = record_mission_review_decision(
            "MISSION-1",
            "send_back",
            comments="Fix the error panel.",
            target_stage="builder",
            database_url="postgres://unit-test",
            connect_factory=lambda _: connections.pop(0),
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(result["mission_status"], "approved")
        update_params = update_connection.cursor_instance.executed[0][1]
        self.assertEqual(update_params["status"], "approved")
        self.assertIn("Fix the error panel.", update_params["metadata_json"])
        self.assertIn('"mission_stage": "returned_to_builder"', update_params["metadata_json"])

    def test_record_mission_review_decision_send_back_normalizes_invalid_ui_target_to_builder(self):
        now = datetime(2026, 6, 30, tzinfo=timezone.utc)
        row = (
            "MISSION-1", "pr_ready", "telegram", "12345", "67890",
            "No UI canary", "No UI canary", "P2", "system improvement", "LEVEL 3",
            "", "", "", {
                "agent_workflow": [
                    {"agent": "planner", "status": "complete"},
                    {"agent": "architect", "status": "complete"},
                    {"agent": "builder", "status": "complete"},
                    {"agent": "tester", "status": "complete"},
                    {"agent": "qa_red_team", "status": "complete"},
                    {"agent": "reviewer", "status": "complete"},
                ],
                "mission_vault": {"mission_stage": "review_ready"},
                "review_packet": {"review_status": "ready_for_owner_review"},
            }, now, now,
        )
        read_connection = FakeConnection([row])
        update_connection = FakeConnection([("MISSION-1",)])
        connections = [read_connection, update_connection]

        result, status_code = record_mission_review_decision(
            "MISSION-1",
            "send_back",
            comments="Fix non-UI verification evidence.",
            target_stage="frontend_design_implementer",
            database_url="postgres://unit-test",
            connect_factory=lambda _: connections.pop(0),
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        update_params = update_connection.cursor_instance.executed[0][1]
        metadata_json = update_params["metadata_json"]
        self.assertIn('"target_stage": "builder"', metadata_json)
        self.assertIn('"return_to_stage": "builder"', metadata_json)
        self.assertIn('"mission_stage": "returned_to_builder"', metadata_json)
        self.assertNotIn("returned_to_frontend_design_implementer", metadata_json)

    def test_mission_status_summary_maps_counts(self):
        result, status_code = mission_status_summary(
            database_url="postgres://unit-test",
            connect_factory=lambda _: FakeConnection([("new", 2), ("planned", 1)]),
        )

        self.assertEqual(status_code, 200)
        self.assertTrue(result["success"])
        self.assertEqual(result["counts"], {"new": 2, "planned": 1})
        self.assertEqual(result["orchestration_throughput"]["missions"], [])

    def test_orchestration_throughput_preserves_unknown_historical_values(self):
        now = datetime.now(timezone.utc)
        rows = [
            ("M-NEW", "pr_ready", {
                "orchestration": {
                    "tier": "T1", "selected_agents": [{"agent": "builder"}],
                    "skipped_agents": [{"agent": "publisher"}], "expansion_history": [],
                    "final_outcome": "owner_ready",
                },
                "agent_execution": {"stages": [{"agent": "builder", "attempt": 1, "elapsed_seconds": 12}]},
            }, now, now),
            ("M-OLD", "blocked", {}, None, None),
        ]

        result = _orchestration_throughput_rows(rows)

        self.assertEqual(result["missions"][0]["selected_agent_count"], 1)
        self.assertEqual(result["missions"][0]["stage_elapsed_seconds"], {"builder": 12})
        self.assertEqual(result["missions"][1]["tier"], "Unavailable")
        self.assertEqual(result["missions"][1]["attempts"], "Unavailable")


if __name__ == "__main__":
    unittest.main()
