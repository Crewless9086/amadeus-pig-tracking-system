"""Synthetic, non-connecting tests for the protected pre-issuance reader.

Every success traverses the real canonical resolver and authority reader.  The
only database implementation here is a closed SQL-dispatch fake.  No fixture
signs a receipt, grants authority, opens a socket or runs Git/processes.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import runpy
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from modules.charlie import mission_store
from modules.charlie.mission_control import build_mission_control_event
from scripts import charlie_mission_admission_guard as guard
from scripts import charlie_mission_admission_read as reader

BASE = "a" * 40
HEAD = "b" * 40
TREE = "c" * 40
DIFF = "d" * 64
BRANCH = "codex/protected-reader-synthetic"
REPOSITORY = "Crewless9086/amadeus-pig-tracking-system"
MISSION = "CMQ-SYNTHETIC-READER-1"
GENERATION = "synthetic-reader-generation"
FILES = ["modules/charlie/synthetic_reader_fixture.py", "tests/test_synthetic_reader_fixture.py"]
NOW = datetime(2026, 12, 28, 19, 0, 0, tzinfo=timezone.utc)
PRIVATE = "SYNTHETIC_PRIVATE_CONTENT_MUST_NOT_APPEAR"
DSN = "postgresql://synthetic_reader@synthetic.invalid/fixture?sslmode=require"
EFFECT_FLAGS = ("authority_granted", "receipt_issued", "release_authorized", "admission_authorized", "operation_authorized", "effects_performed")
CANDIDATE_KEYS = {"pr_number", "base_sha", "head_sha", "tree_sha", "branch", "diff_sha256", "changed_file_count", "changed_files_sha256", "governance_reads_sha256"}
CANONICAL_KEYS = {"mission_id", "root_mission_id", "generation", "mission_status", "linkage_kind", "linkage_match", "contract_match", "family_match", "owner_correction_validated", "collision_digest_match", "contract_sha256", "family_sha256", "packet_sha256", "latest_correction_sha256", "collision_snapshot_sha256", "active_claim_count", "admission_present", "admission_state", "admission_sha256"}
SNAPSHOT_FLAGS = ("read_only", "repeatable_read", "role_checked", "bounds_checked", "backend_identity_stable", "rollback_completed", "connection_closed")
SAFE_MAIN_OUTPUTS = {}
TOP_KEYS = {"version", "status", "success", "inspection_complete", "canonical_inputs_match", "reason_code", "candidate", "canonical", "snapshot", *EFFECT_FLAGS}


def normalized(sql):
    return " ".join(str(sql).lower().split())


def pull():
    return {"number": 1527, "state": "open", "merged_at": None,
            "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPOSITORY}},
            "head": {"ref": BRANCH, "sha": HEAD, "repo": {"full_name": REPOSITORY}}}


def git_result():
    governance = [{"path": "docs/09-vault-brain/00-governance/AGENTIC_OPERATING_MISSION_STANDARD.md",
                   "git_blob": "e" * 40, "filesystem_sha256": "f" * 64,
                   "byte_count": 1234, "physical_line_count": 24,
                   "complete_byte_read": True}]
    return {"base_sha": BASE, "head_sha": HEAD, "tree_sha": TREE,
            "changed_files": list(FILES), "diff_sha256": DIFF,
            "governance_reads": governance}


def metadata():
    return {"review_packet": {"pr_number": 1527, "candidate_revision": HEAD,
                              "branch_name": BRANCH, "candidate_diff_sha256": DIFF,
                              "changed_files": list(FILES), "protected_operations": []},
            "mission_family": {"root_mission_id": MISSION, "generation": GENERATION},
            "mission_admission_contract": {"generation": GENERATION, "base_sha": BASE,
                "branch": BRANCH, "allowed_files": list(FILES), "forbidden_files": ["*"],
                "allowed_effects": ["repository_candidate_validation"],
                "forbidden_effects": ["hardware_action", "production_mutation"],
                "required_tests": ["charlie-core", "mission-admission"],
                "operational_acceptance": ["Independent review; stop before ungoverned operation"]}}


def mission_tuple(meta, mission_id=MISSION):
    return (mission_id, "pr_ready", "synthetic", PRIVATE + "_USER", PRIVATE + "_CHAT",
            PRIVATE + "_RAW", PRIVATE + "_TITLE", "normal", "software", "LEVEL 0",
            PRIVATE + "_NEXT", PRIVATE + "_DECISION", "not_requested",
            copy.deepcopy(meta), NOW - timedelta(days=1), NOW)


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []
        self.closed = False
        self.close_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        self.close()
        return False

    def execute(self, sql, parameters=None):
        c = self.connection
        text = normalized(sql)
        c.trace.append((text, copy.deepcopy(parameters)))
        if text.startswith(("insert ", "update ", "delete ", "create ", "alter ", "drop ", "truncate ", "grant ", "revoke ", "commit")):
            c.forbidden_sql.append(text)
            raise AssertionError("synthetic mutation tripwire")
        if c.fail_query and c.fail_query in text:
            raise TimeoutError(PRIVATE)
        self.rows = []
        if text.startswith("set "):
            return self
        if text.startswith("show "):
            self.rows = [(c.settings.get(text[5:], "unexpected"),)]
        elif "from pg_roles where rolname=current_user" in text:
            self.rows = [c.role]
        elif text.startswith("select has_database_privilege"):
            self.rows = [c.create_privileges]
        elif text.startswith("select has_table_privilege"):
            self.rows = [c.table_privileges]
        elif "current_setting('transaction_isolation')" in text:
            c.identity_reads += 1
            pid = c.backend_pid if c.identity_reads == 1 else c.final_backend_pid
            self.rows = [(c.isolation, c.effective_read_only, pid, NOW + timedelta(seconds=c.identity_reads), c.settings["statement_timeout"], c.settings["lock_timeout"], c.settings["idle_in_transaction_session_timeout"])]
        elif "from public.charlie_missions" in text and "limit %(limit)s" in text:
            c.application_selects += 1
            self.rows = [mission_tuple(x[1], x[0]) if isinstance(x, tuple) else mission_tuple(x) for x in c.cohort]
        elif text.startswith("select status,coalesce(metadata_json") and "from public.charlie_missions" in text:
            c.application_selects += 1
            self.rows = [] if c.mission_missing else [("pr_ready", copy.deepcopy(c.meta), NOW)]
        elif "from public.charlie_mission_events" in text and "owner_correction_recorded" in text:
            c.application_selects += 1
            self.rows = [] if c.correction is None else [(c.correction["event_id"], copy.deepcopy(c.correction), c.correction_recorded_by)]
        elif text.startswith("select mission_id,status,coalesce(metadata_json") and "from public.charlie_missions" in text:
            c.application_selects += 1
            self.rows = copy.deepcopy(c.claims)
        else:
            raise AssertionError("unrecognized synthetic SQL: " + text)
        if c.partial_query and c.partial_query in text:
            self.rows = [("partial",)]
        return self

    def fetchone(self):
        return copy.deepcopy(self.rows[0]) if self.rows else None

    def fetchall(self):
        return copy.deepcopy(self.rows)

    def close(self):
        self.close_calls += 1
        self.closed = True
        if self.connection.fail_cursor_close:
            raise RuntimeError(PRIVATE)


class FakeConnection:
    def __init__(self):
        self.meta = metadata()
        self.cohort = [self.meta]
        self.correction = build_mission_control_event(MISSION, {
            "event_type": "owner_correction_recorded", "summary": PRIVATE,
            "corrects_event_id": "CORE-MISSION-CONTROL-SYNTHETIC-PRIOR",
            "evidence_refs": ["synthetic:fixture-only"]}, recorded_by="synthetic-owner", now=NOW)
        self.correction_recorded_by = "synthetic-owner"
        self.claims = [("CMQ-SYNTHETIC-UNRELATED", "in_progress",
                        {"review_packet": {"changed_files": ["tests/unrelated_fixture.py"]}}, NOW)]
        self.settings = {"transaction_read_only": "on", "statement_timeout": "10s",
                         "lock_timeout": "3s", "idle_in_transaction_session_timeout": "10s"}
        self.role = (False, False, False, False, False)
        self.create_privileges = (False, False)
        self.table_privileges = (True, False)
        self.isolation = "repeatable read"
        self.effective_read_only = "on"
        self.backend_pid = 9001
        self.final_backend_pid = 9001
        self.trace = []
        self.cursors = []
        self.forbidden_sql = []
        self.application_selects = 0
        self.identity_reads = 0
        self.rollback_calls = 0
        self.commit_calls = 0
        self.close_calls = 0
        self.context_entries = 0
        self.context_exits = 0
        self.closed = False
        self.autocommit = False
        self.fail_rollback = False
        self.fail_close = False
        self.fail_cursor_close = False
        self.fail_query = None
        self.partial_query = None
        self.mission_missing = False

    def cursor(self):
        c = FakeCursor(self)
        self.cursors.append(c)
        return c

    def __enter__(self):
        self.context_entries += 1
        return self

    def __exit__(self, kind, value, traceback):
        self.context_exits += 1
        return False

    def rollback(self):
        self.rollback_calls += 1
        if self.fail_rollback:
            raise RuntimeError(PRIVATE)

    def commit(self):
        self.commit_calls += 1
        raise AssertionError("synthetic commit tripwire")

    def close(self):
        self.close_calls += 1
        if self.fail_close:
            raise RuntimeError(PRIVATE)
        self.closed = True


class ReaderFixture:
    def __init__(self):
        self.connection = FakeConnection()
        self.connect_calls = []
        self.pull_calls = []
        self.git_calls = []
        self.pulls = [pull(), pull()]
        self.git = git_result()
        self.environ = {"GITHUB_REPOSITORY": REPOSITORY,
                        "GITHUB_TOKEN": "synthetic-noncredential",
                        "CHARLIE_ADMISSION_READ_DATABASE_URL": DSN}
        self.connect_failure = None
        self.clock_calls = 0

    def clock(self):
        self.clock_calls += 1
        return NOW if self.clock_calls == 1 else NOW + timedelta(seconds=5)

    def connect(self, *args, **kwargs):
        self.connect_calls.append((args, kwargs))
        if self.connect_failure:
            raise self.connect_failure
        return self.connection

    def pull_reader(self, number, token):
        self.pull_calls.append((number, token))
        if len(self.pull_calls) > len(self.pulls):
            raise AssertionError("extra synthetic GitHub read")
        return copy.deepcopy(self.pulls[len(self.pull_calls)-1])

    def git_reader(self, base, head):
        self.git_calls.append((base, head))
        return copy.deepcopy(self.git)

    def arguments(self):
        return {"environ": dict(self.environ), "connect": self.connect,
                "pull_reader": self.pull_reader, "git_reader": self.git_reader,
                "clock": self.clock, "monotonic": lambda: 1.0}

    def read(self, number=1527, head=HEAD, base=BASE, **overrides):
        arguments = self.arguments()
        arguments.update(overrides)
        return reader.read_current_candidate(number, head, base, **arguments)


class ProtectedReadTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        for name in ("sign_mission_admission_receipt", "_replace_receipt_marker",
                     "append_mission_admission_event", "_signing_authority",
                     "_require_exact_admission_projection", "_authority_key"):
            self.stack.enter_context(patch.object(guard, name, side_effect=AssertionError("synthetic protected-effect tripwire"), create=True))
        self.addCleanup(self.stack.close)

    def assert_no_grant(self, result):
        self.assertEqual(set(result), TOP_KEYS)
        self.assertNotIn("ready", result)
        for name in EFFECT_FLAGS:
            self.assertIs(result[name], False, name)
        serialized = json.dumps(result, sort_keys=True)
        for forbidden in (PRIVATE, DSN, "synthetic-noncredential", "SYNTHETIC-UNRELATED"):
            self.assertNotIn(forbidden, serialized)

    def assert_closed(self, fixture):
        c = fixture.connection
        self.assertEqual(c.commit_calls, 0)
        self.assertFalse(c.forbidden_sql)
        self.assertLessEqual(len(fixture.connect_calls), 1)
        if fixture.connect_calls and fixture.connect_failure is None:
            self.assertEqual(c.rollback_calls, 1)
            self.assertEqual(c.close_calls, 1)
            self.assertTrue(c.closed)
            self.assertTrue(all(cur.closed for cur in c.cursors))
            self.assertEqual(c.context_entries, 0)
            self.assertEqual(c.context_exits, 0)

    def assert_refused(self, fixture, result):
        self.assert_no_grant(result)
        self.assertFalse(result["success"])
        self.assertFalse(result["inspection_complete"])
        self.assertFalse(result["canonical_inputs_match"])
        self.assertIsNone(result["candidate"])
        self.assertIsNone(result["canonical"])
        self.assert_closed(fixture)

    def test_complete_actual_resolver_and_authority_without_issued_admission(self):
        f = ReaderFixture()
        result = f.read()
        self.assert_no_grant(result)
        self.assertEqual(result["status"], "PASS_READ_ONLY_CURRENT_CANONICAL_INSPECTION")
        self.assertIs(result["success"], True)
        self.assertIs(result["inspection_complete"], True)
        self.assertIs(result["canonical_inputs_match"], True)
        self.assertEqual(set(result["candidate"]), CANDIDATE_KEYS)
        self.assertEqual(set(result["canonical"]), CANONICAL_KEYS)
        self.assertEqual(result["canonical"]["mission_id"], MISSION)
        self.assertEqual(result["canonical"]["generation"], GENERATION)
        self.assertFalse(result["canonical"]["admission_present"])
        self.assertEqual(result["canonical"]["admission_state"], "missing")
        self.assertIsNone(result["canonical"]["admission_sha256"])
        self.assertEqual(result["canonical"]["active_claim_count"], 1)
        self.assertTrue(all(result["snapshot"][name] for name in SNAPSHOT_FLAGS))
        self.assertGreaterEqual(f.connection.application_selects, 4)
        self.assertEqual(f.connection.identity_reads, 2)
        self.assertEqual(len(f.pull_calls), 2)
        self.assertEqual(f.git_calls, [(BASE, HEAD)])
        self.assert_closed(f)

    def test_startup_options_and_setup_precede_all_business_selects(self):
        f = ReaderFixture(); result = f.read()
        self.assertTrue(result["success"])
        args, kwargs = f.connect_calls[0]
        self.assertEqual(args, (DSN,))
        self.assertEqual(kwargs["connect_timeout"], 3)
        options = kwargs["options"]
        for token in ("default_transaction_read_only=on", "statement_timeout=10000", "lock_timeout=3000", "idle_in_transaction_session_timeout=10000"):
            self.assertIn(token, options)
        sql = [x[0] for x in f.connection.trace]
        first_app = next(i for i, s in enumerate(sql) if "from public.charlie_missions" in s)
        for setting in ("show transaction_read_only", "show statement_timeout", "show lock_timeout", "show idle_in_transaction_session_timeout"):
            self.assertIn(setting, sql[:first_app])
        self.assertTrue(any("repeatable read" in s and "read only" in s for s in sql[:first_app]))
        self.assertTrue(any("has_table_privilege" in s for s in sql[:first_app]))
        self.assert_closed(f)

    def test_existing_admission_is_observed_without_receipt_or_signing(self):
        f = ReaderFixture(); f.connection.meta["mission_admission"] = {"status": "active", "opaque": PRIVATE}
        result = f.read()
        self.assertTrue(result["success"])
        self.assertTrue(result["canonical"]["admission_present"])
        self.assertIsInstance(result["canonical"]["admission_sha256"], str)
        self.assert_no_grant(result); self.assert_closed(f)

    def test_unknown_admission_status_never_exports_private_status(self):
        f = ReaderFixture(); f.connection.meta["mission_admission"] = {"status": PRIVATE}
        result = f.read()
        self.assertTrue(result["success"])
        self.assertEqual(result["canonical"]["admission_state"], "unrecognized")
        self.assert_no_grant(result); self.assert_closed(f)

    def test_no_active_claims_is_complete_empty_snapshot_not_missing_read(self):
        f = ReaderFixture(); f.connection.claims = []
        result = f.read(); self.assertTrue(result["success"])
        self.assertEqual(result["canonical"]["active_claim_count"], 0)
        self.assert_closed(f)

    def test_malformed_input_refuses_before_connection(self):
        for number, head, base in [(True, HEAD, BASE), (0, HEAD, BASE), (-1, HEAD, BASE), ("1527", HEAD, BASE), (1527, "bad", BASE), (1527, HEAD.upper(), BASE), (1527, HEAD, "bad"), (1527, HEAD, HEAD)]:
            with self.subTest(number=number, head=head, base=base):
                f = ReaderFixture(); result = f.read(number, head, base)
                self.assert_refused(f, result); self.assertEqual(len(f.connect_calls), 0)

    def test_missing_read_dsn_cannot_fall_back_to_ordinary_database_url(self):
        f = ReaderFixture(); del f.environ["CHARLIE_ADMISSION_READ_DATABASE_URL"]
        f.environ["DATABASE_URL"] = DSN
        self.assert_refused(f, f.read()); self.assertEqual(f.connect_calls, [])

    def test_pull_identity_substitution_and_closed_or_merged_refuse(self):
        mutations = [lambda p: p.update(state="closed"), lambda p: p.update(merged_at="2026-01-01T00:00:00Z"),
                     lambda p: p["base"].update(ref="other"), lambda p: p["base"].update(sha="e"*40),
                     lambda p: p["head"].update(sha="f"*40), lambda p: p["head"]["repo"].update(full_name="other/repository"),
                     lambda p: p["base"]["repo"].update(full_name="other/repository"), lambda p: p.update(number=1528)]
        for mutate in mutations:
            with self.subTest(mutation=mutations.index(mutate)):
                f = ReaderFixture(); mutate(f.pulls[0]); self.assert_refused(f, f.read())

    def test_git_identity_substitution_refuses_without_db(self):
        for key, value in [("base_sha", "e"*40), ("head_sha", "f"*40), ("tree_sha", "bad"), ("diff_sha256", "bad"), ("changed_files", []), ("changed_files", ["../escape.py"]), ("governance_reads", [])]:
            with self.subTest(key=key, value=value):
                f = ReaderFixture(); f.git[key] = value
                self.assert_refused(f, f.read()); self.assertEqual(f.connect_calls, [])

    def test_post_read_changed_pull_is_refused_after_cleanup(self):
        f = ReaderFixture(); f.pulls[1]["head"]["sha"] = "f"*40
        self.assert_refused(f, f.read()); self.assertEqual(len(f.pull_calls), 2)

    def test_bad_contract_or_family_is_not_rebound(self):
        changes = [lambda m: m.pop("mission_admission_contract"), lambda m: m.pop("mission_family"),
                   lambda m: m["mission_admission_contract"].update(base_sha="e"*40),
                   lambda m: m["mission_admission_contract"].update(branch="other"),
                   lambda m: m["mission_admission_contract"].update(allowed_files=["wrong.py"]),
                   lambda m: m["mission_family"].update(generation=""),
                   lambda m: m["mission_admission_contract"].update(generation="other")]
        for mutate in changes:
            with self.subTest(mutation=changes.index(mutate)):
                f = ReaderFixture(); mutate(f.connection.meta)
                self.assert_refused(f, f.read())

    def test_full_or_duplicate_or_empty_linkage_cohort_refuses(self):
        for count in (0, 2, 50, 51):
            with self.subTest(count=count):
                f = ReaderFixture(); f.connection.cohort = [(MISSION + "-" + str(i), copy.deepcopy(f.connection.meta)) for i in range(count)]
                self.assert_refused(f, f.read())

    def test_missing_canonical_mission_refuses(self):
        f = ReaderFixture(); f.connection.mission_missing = True
        self.assert_refused(f, f.read())

    def test_missing_or_invalid_correction_fails_actual_authority_reader(self):
        changes = [lambda c: setattr(c, "correction", None),
                   lambda c: c.correction.update(mission_id="CMQ-OTHER"),
                   lambda c: c.correction.update(event_type="created"),
                   lambda c: c.correction.update(contract_version="wrong"),
                   lambda c: c.correction.update(corrects_event_id=""),
                   lambda c: setattr(c, "correction_recorded_by", "wrong-owner")]
        for mutate in changes:
            with self.subTest(mutation=changes.index(mutate)):
                f = ReaderFixture(); mutate(f.connection); self.assert_refused(f, f.read())

    def test_present_nonobject_admission_is_not_silently_missing(self):
        for value in (PRIVATE, [PRIVATE], 3, False):
            with self.subTest(value=value):
                f = ReaderFixture(); f.connection.meta["mission_admission"] = value
                self.assert_refused(f, f.read())

    def test_partial_claim_and_mission_rows_fail_closed(self):
        for fragment in ("where status = any", "where mission_id=%(mission_id)s limit 1", "owner_correction_recorded"):
            with self.subTest(fragment=fragment):
                f = ReaderFixture(); f.connection.partial_query = fragment
                self.assert_refused(f, f.read())

    def test_effective_readonly_or_timeout_false_refuses_before_business_select(self):
        for key, value in [("transaction_read_only", "off"), ("statement_timeout", "0"), ("lock_timeout", "30s"), ("idle_in_transaction_session_timeout", "0")]:
            with self.subTest(key=key):
                f = ReaderFixture(); f.connection.settings[key] = value
                self.assert_refused(f, f.read()); self.assertEqual(f.connection.application_selects, 0)

    def test_effective_snapshot_not_repeatable_read_or_readonly_refuses(self):
        for attribute, value in [("isolation", "read committed"), ("effective_read_only", "off")]:
            with self.subTest(attribute=attribute):
                f = ReaderFixture(); setattr(f.connection, attribute, value)
                self.assert_refused(f, f.read()); self.assertEqual(f.connection.application_selects, 0)

    def test_privilege_refusals_precede_any_canonical_select(self):
        changes = [("role", (True, False, False, False, False)), ("role", (False, True, False, False, False)),
                   ("role", (False, False, True, False, False)), ("role", (False, False, False, True, False)),
                   ("role", (False, False, False, False, True)), ("role", None),
                   ("create_privileges", (True, False)), ("create_privileges", (False, True)),
                   ("table_privileges", (False, False)), ("table_privileges", (True, True))]
        for attribute, value in changes:
            with self.subTest(attribute=attribute, value=value):
                f = ReaderFixture(); setattr(f.connection, attribute, value)
                self.assert_refused(f, f.read()); self.assertEqual(f.connection.application_selects, 0)

    def test_backend_identity_change_cannot_produce_complete_pass(self):
        f = ReaderFixture(); f.connection.final_backend_pid = 9002
        self.assert_refused(f, f.read())

    def test_application_select_timeout_closes_without_retry_or_private_error(self):
        for fragment in ("limit %(limit)s", "owner_correction_recorded", "where status = any"):
            with self.subTest(fragment=fragment):
                f = ReaderFixture(); f.connection.fail_query = fragment
                self.assert_refused(f, f.read()); self.assertEqual(len(f.connect_calls), 1)

    def test_one_connection_failure_never_retries_or_substitutes(self):
        f = ReaderFixture(); f.connect_failure = OSError(PRIVATE)
        self.assert_refused(f, f.read()); self.assertEqual(len(f.connect_calls), 1)
        self.assertEqual(f.connection.trace, [])

    def test_cleanup_failures_never_publish_complete_success(self):
        for attribute in ("fail_rollback", "fail_close", "fail_cursor_close"):
            with self.subTest(attribute=attribute):
                f = ReaderFixture(); setattr(f.connection, attribute, True)
                result = f.read(); self.assert_no_grant(result)
                self.assertFalse(result["success"]); self.assertFalse(result["inspection_complete"])
                self.assertFalse(result["canonical_inputs_match"])
                self.assertLessEqual(len(f.connect_calls), 1)
                self.assertEqual(f.connection.commit_calls, 0)
                self.assertEqual(f.connection.close_calls, 1)

    def test_main_stdout_is_one_sanitized_json_object_and_no_grant(self):
        f = ReaderFixture(); stream = io.StringIO()
        with redirect_stdout(stream):
            code = reader.main(["--pull-request-number", "1527", "--expected-head-sha", HEAD, "--expected-base-sha", BASE], **f.arguments())
        self.assertEqual(code, 0)
        lines = stream.getvalue().splitlines(); self.assertEqual(len(lines), 1)
        result = json.loads(lines[0]); self.assert_no_grant(result)
        self.assertEqual(result["status"], "PASS_READ_ONLY_CURRENT_CANONICAL_INSPECTION")
        SAFE_MAIN_OUTPUTS["pass"] = stream.getvalue().strip()
        self.assert_closed(f)


    def test_main_refusal_is_sanitized_and_not_a_business_grant(self):
        f = ReaderFixture(); stream = io.StringIO()
        with redirect_stdout(stream):
            code = reader.main(["--pull-request-number", "1527", "--expected-head-sha", "bad", "--expected-base-sha", BASE], **f.arguments())
        self.assertEqual(code, 2)
        result = json.loads(stream.getvalue()); self.assert_refused(f, result)
        SAFE_MAIN_OUTPUTS["refused"] = stream.getvalue().strip()

    def test_existing_valid_dispatch_authorization_uses_actual_resolver(self):
        f = ReaderFixture(); f.connection.meta.pop("review_packet")
        f.connection.meta["dispatch_authorization"] = {"status": "valid", "base_sha": BASE,
            "branch": BRANCH, "allowed_files": list(FILES), "generation": GENERATION,
            "allowed_effects": ["repository_candidate_validation"],
            "forbidden_effects": ["hardware_action"]}
        result = f.read(); self.assertTrue(result["success"])
        self.assertEqual(result["canonical"]["linkage_kind"], "dispatch_authorization")
        self.assert_no_grant(result); self.assert_closed(f)

    def test_changed_packet_file_set_is_not_replaced_with_public_assertion(self):
        f = ReaderFixture(); f.connection.meta["review_packet"]["changed_files"] = ["wrong.py"]
        self.assert_refused(f, f.read())

    def test_49_row_complete_cohort_can_match_without_claiming_50_complete(self):
        f = ReaderFixture(); others = []
        for i in range(48):
            m = metadata(); m["review_packet"]["pr_number"] = 100 + i
            others.append(("CMQ-SYNTHETIC-OTHER-" + str(i), m))
        f.connection.cohort = [(MISSION, f.connection.meta)] + others
        result = f.read(); self.assertTrue(result["success"]); self.assert_closed(f)

    def test_dsn_options_are_rejected_before_any_connector_call(self):
        for suffix in ("&options=-c%20statement_timeout%3D0", "&options=", "&options=-c%20default_transaction_read_only%3Doff"):
            with self.subTest(suffix=suffix):
                f = ReaderFixture(); f.environ["CHARLIE_ADMISSION_READ_DATABASE_URL"] = DSN + suffix
                self.assert_refused(f, f.read()); self.assertEqual(f.connect_calls, [])

    def test_default_pull_implementation_constructs_get_only_requests(self):
        f = ReaderFixture(); calls = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, limit):
                self_limit = limit
                if self_limit != 1048576: raise AssertionError("unexpected read limit")
                return json.dumps(pull()).encode()
        def opener(req, **kwargs):
            calls.append((req.get_method(), req.full_url, req.data, kwargs))
            if req.get_method() != "GET" or req.data is not None:
                raise AssertionError("synthetic PATCH/effect tripwire")
            return Response()
        with patch.object(guard.url_request, "urlopen", side_effect=opener):
            result = f.read(pull_reader=None)
        self.assertTrue(result["success"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(x[:3] == ("GET", "https://api.github.com/repos/" + REPOSITORY + "/pulls/1527", None) for x in calls))
        self.assert_no_grant(result); self.assert_closed(f)

    def test_default_git_reader_uses_only_mocked_pure_git_reads(self):
        f = ReaderFixture(); calls = []; patch_bytes = b"synthetic full-index diff\n"
        f.connection.meta["review_packet"]["candidate_diff_sha256"] = guard.canonical_candidate_diff(FILES, patch_bytes)
        def text(*args):
            calls.append(("text", args))
            if args == ("rev-parse", "HEAD"): return BASE
            if args == ("rev-parse", BASE + "^{commit}"): return BASE
            if args == ("rev-parse", HEAD + "^{commit}"): return HEAD
            if args == ("diff", "--no-ext-diff", "--no-textconv", "--name-only", "--diff-filter=ACMRDTUXB", BASE, HEAD, "--"): return "\n".join(FILES)
            if len(args) == 2 and args[0] == "rev-parse" and args[1].startswith(HEAD + ":"): return "e"*40
            raise AssertionError("non-read synthetic Git command: " + repr(args))
        def raw(*args):
            calls.append(("bytes", args))
            if args == ("rev-parse", "HEAD"): return BASE.encode()
            if args == ("diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index", BASE, HEAD, "--"): return patch_bytes
            if args == ("rev-parse", HEAD + "^{tree}"): return TREE.encode()
            if len(args) == 2 and args[0] == "show" and args[1].startswith(HEAD + ":"): return b"synthetic complete governance bytes\n"
            raise AssertionError("non-read synthetic Git command: " + repr(args))
        with patch.object(guard, "_git_text", side_effect=text), patch.object(guard, "_git_bytes", side_effect=raw):
            result = f.read(git_reader=None)
        self.assertTrue(result["success"])
        self.assertTrue(calls)
        self.assertFalse(any("fetch" in args or "checkout" in args or "push" in args for _, args in calls))
        self.assert_closed(f)

    def test_default_git_head_substitution_fails_before_connection(self):
        f = ReaderFixture()
        with patch.object(guard, "_git_bytes", return_value=b"f"*40):
            self.assert_refused(f, f.read(git_reader=None))
        self.assertEqual(f.connect_calls, [])

    def test_direct_script_entry_with_scripts_only_path_reaches_configuration_guard(self):
        self.assertNotIn("CHARLIE_ADMISSION_READ_DATABASE_URL", os.environ)
        self.assertNotIn("GITHUB_TOKEN", os.environ)
        script = Path(reader.__file__).resolve()
        package_prefix = script.parents[1]
        old_modules = {k: v for k, v in sys.modules.items() if k == "scripts" or k.startswith("scripts.")}
        library_paths = [x for x in sys.path if x and Path(x).resolve() != package_prefix]
        library_paths = [x for x in library_paths if str(Path(x).resolve()).lower().startswith((str(Path(sys.base_prefix).resolve()).lower(), str(Path(sys.prefix).resolve()).lower()))]
        stream = io.StringIO()
        try:
            for name in old_modules: sys.modules.pop(name, None)
            with patch.object(sys, "path", [str(script.parent)] + library_paths), patch.object(sys, "argv", [str(script), "--pull-request-number", "1527", "--expected-head-sha", HEAD, "--expected-base-sha", BASE]), redirect_stdout(stream):
                with self.assertRaises(SystemExit) as raised:
                    runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(raised.exception.code, 2)
            result = json.loads(stream.getvalue())
            self.assertEqual(result["reason_code"], "configuration_unavailable")
            self.assert_no_grant(result)
        finally:
            for name in list(sys.modules):
                if name == "scripts" or name.startswith("scripts."): sys.modules.pop(name, None)
            sys.modules.update(old_modules)


    def test_complete_contract_requires_all_existing_nonempty_string_lists(self):
        names = ("allowed_files", "forbidden_files", "allowed_effects", "forbidden_effects", "required_tests", "operational_acceptance")
        for name in names:
            for value in (None, [], "invalid", [""], ["duplicate", "duplicate"], [False]):
                with self.subTest(field=name, value=value):
                    f = ReaderFixture(); f.connection.meta["mission_admission_contract"][name] = value
                    self.assert_refused(f, f.read())
        for name in names:
            with self.subTest(missing=name):
                f = ReaderFixture(); f.connection.meta["mission_admission_contract"].pop(name)
                self.assert_refused(f, f.read())

    def test_expired_local_read_budget_refuses_without_connection_or_retry(self):
        f = ReaderFixture(); ticks = iter([0.0, 61.0])
        self.assert_refused(f, f.read(monotonic=lambda: next(ticks)))
        self.assertEqual(f.connect_calls, [])



    def test_parsed_effective_tls_must_require_before_connector(self):
        from psycopg.conninfo import conninfo_to_dict
        cases = [(DSN + "&sslmode=disable", "disable"),
                 (DSN + "&sslmode=prefer", "prefer"),
                 ("postgresql://synthetic_reader:sslmode=require@synthetic.invalid/fixture?sslmode=disable", "disable")]
        for supplied, effective in cases:
            with self.subTest(effective=effective, case=cases.index((supplied, effective))):
                # Exercise the actual pure libpq parser, not a fabricated
                # interpretation of duplicate parameters or URI user-info.
                self.assertIn("sslmode=require", supplied)
                self.assertEqual(conninfo_to_dict(supplied)["sslmode"], effective)
                f = ReaderFixture(); f.environ["CHARLIE_ADMISSION_READ_DATABASE_URL"] = supplied
                result = f.read(); self.assert_refused(f, result)
                self.assertEqual(f.connect_calls, [])
                self.assertNotIn(supplied, json.dumps(result))



class ExistingGuardCompatibilityTests(unittest.TestCase):
    def expected_trace(self):
        result = ["set transaction read only", "set local statement_timeout='10000ms'",
                  "set local lock_timeout='3000ms'", "set local idle_in_transaction_session_timeout='10000ms'",
                  "show transaction_read_only", "show statement_timeout", "show lock_timeout",
                  "show idle_in_transaction_session_timeout",
                  "select rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls from pg_roles where rolname=current_user",
                  "select has_database_privilege(current_user,current_database(),'create'),has_schema_privilege(current_user,'public','create')"]
        result += ["select has_table_privilege(current_user,%s,'select'),has_table_privilege(current_user,%s,'insert,update,delete,truncate,references,trigger')"] * 3
        return result

    def test_shared_validator_keeps_exact_legacy_sql_order(self):
        c = FakeConnection()
        with c.cursor() as cursor: guard._validate_protected_connection(cursor)
        self.assertEqual([x[0] for x in c.trace], self.expected_trace())
        self.assertEqual([x[1] for x in c.trace[-3:]], [("public." + x, "public." + x) for x in ("charlie_missions", "charlie_mission_events", "operational_events")])
        self.assertEqual(c.commit_calls, 0)

    def test_existing_probe_uses_same_validator_trace_and_default_connect_signature(self):
        c = FakeConnection(); calls = []
        def connect(*args, **kwargs): calls.append((args, kwargs)); return c
        with patch.dict(sys.modules, {"psycopg": SimpleNamespace(connect=connect)}):
            self.assertEqual(guard._protected_database_url({"CHARLIE_ADMISSION_READ_DATABASE_URL": DSN}), DSN)
        self.assertEqual(calls, [((DSN,), {"connect_timeout": 3})])
        self.assertEqual([x[0] for x in c.trace], self.expected_trace())
        self.assertEqual(c.context_entries, 1); self.assertEqual(c.context_exits, 1)

    def test_default_resolver_does_not_add_optional_factory_or_complete_flag(self):
        c = FakeConnection(); row = mission_store._mission_row(mission_tuple(c.meta)); calls = []
        def listing(**kwargs): calls.append(kwargs); return {"success": True, "missions": [row]}, 200
        with patch.object(guard, "list_missions", side_effect=listing):
            result = guard._canonical_contract_for_pull(1527, BASE, HEAD, BRANCH, DIFF, FILES, DSN)
        self.assertEqual(result[0]["mission_id"], MISSION)
        self.assertEqual(calls, [{"limit": 100, "database_url": DSN}])

    def test_resolver_only_forwards_factory_when_explicitly_supplied(self):
        c = FakeConnection(); row = mission_store._mission_row(mission_tuple(c.meta)); factory = object(); calls = []
        def listing(**kwargs): calls.append(kwargs); return {"success": True, "missions": [row]}, 200
        with patch.object(guard, "list_missions", side_effect=listing):
            guard._canonical_contract_for_pull(1527, BASE, HEAD, BRANCH, DIFF, FILES, DSN, connect_factory=factory, require_complete=True)
        self.assertEqual(calls, [{"limit": 100, "database_url": DSN, "connect_factory": factory}])


if __name__ == "__main__":
    unittest.main()
