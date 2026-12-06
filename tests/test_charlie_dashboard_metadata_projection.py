"""Portable unittest regressions; PostgreSQL tests require an explicit disposable URL.

CI: existing audit-rails DATABASE_URL points to loopback amadeus_test. No
application imports, dotenv, shared tables, source writes or production fallback.
"""
from pathlib import Path
from datetime import datetime, timezone, timedelta
import ast
import json
import os
import unittest
from urllib.parse import urlparse

import psycopg
from psycopg.conninfo import conninfo_to_dict

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "mission_store.py" if (ROOT / "mission_store.py").exists() else ROOT.parent / "modules/charlie/mission_store.py"

def load():
    tree = ast.parse(SOURCE.read_text(encoding="utf8"))
    names = {"_throughput_metadata_select", "_orchestration_throughput_rows", "mission_status_summary"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = {"json": json}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), ns)
    return ns

MODEL = load()
NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)

def disposable_url(url):
    target = urlparse(url)
    if target.scheme not in {"postgres", "postgresql"}:
        raise AssertionError("explicit PostgreSQL URI required")
    fields = conninfo_to_dict(url)
    allowed = {"host", "hostaddr", "port", "user", "password", "dbname", "sslmode", "sslrootcert", "connect_timeout"}
    if set(fields) - allowed or fields.get("host") not in {"localhost", "127.0.0.1", "::1"}:
        raise AssertionError("loopback disposable target required")
    if fields.get("hostaddr", "127.0.0.1") not in {"127.0.0.1", "::1"}:
        raise AssertionError("loopback address required")
    if fields.get("dbname") not in {"amadeus_test", "charlie_phase_two_registration_test"}:
        raise AssertionError("named disposable database required")
    return url

def outcome(metadata):
    try:
        result = MODEL["_orchestration_throughput_rows"]([("M", "paused", metadata, NOW, NOW + timedelta(seconds=5))])
        return ("ok", json.dumps(result, sort_keys=True, ensure_ascii=False))
    except Exception as exc:
        return ("error", type(exc).__name__, str(exc))

VALUES = [None, True, False, 0, 1, "invalid", [], {}, [1, {"x": 2}]]
CASES = [json.dumps({"orchestration": {"tier": "string-encoded", "selected_agents": ["a"]}}), "{malformed"] + VALUES
CASES += [{"orchestration": v, "agent_execution": v, "owner_review_decisions": v, "review_packet": v} for v in VALUES]
for key in ["selected_agents", "skipped_agents", "expansion_history", "elapsed_seconds", "backflow_count", "tier", "final_outcome"]:
    CASES += [{"orchestration": {key: v}} for v in VALUES]
for key in ["stages", "backflow_events"]:
    CASES += [{"agent_execution": {key: v}} for v in VALUES + [[None, {}, {"agent": "a", "attempt": 2, "elapsed_seconds": 3, "unused": "big"}], [{"attempt": "bad"}]]]
CASES += [{"review_packet": {"blocked_reason": v}, "owner_review_decisions": v} for v in VALUES]

class DisposableTargetTests(unittest.TestCase):
    def test_rejects_non_disposable_before_connect(self):
        for value in ["", "postgresql://postgres@remote/amadeus_test", "postgresql://postgres@localhost/postgres", "postgresql://postgres@localhost/amadeus_test?hostaddr=192.0.2.1", "postgresql://postgres@localhost/amadeus_test?options=-csearch_path=public"]:
            with self.subTest(value=value), self.assertRaises((AssertionError, psycopg.ProgrammingError)):
                disposable_url(value)
        self.assertEqual(disposable_url("postgresql://postgres@localhost/amadeus_test"), "postgresql://postgres@localhost/amadeus_test")

class DashboardProjectionPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = os.environ.get("DATABASE_URL", "").strip()
        if not url:
            raise unittest.SkipTest("explicit disposable DATABASE_URL not configured")
        cls.url = disposable_url(url)

    def setUp(self):
        self.db = psycopg.connect(self.url, connect_timeout=3)
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.db.execute("set local statement_timeout='3s'")
        self.db.execute("set local lock_timeout='1s'")
        self.assertIn(self.db.info.host, {"localhost", "127.0.0.1", "::1"})
        self.assertIn(self.db.info.dbname, {"amadeus_test", "charlie_phase_two_registration_test"})

    def project(self, value):
        return self.db.execute("select " + MODEL["_throughput_metadata_select"]() + " from (select %s::jsonb metadata_json) fixture", (json.dumps(value, ensure_ascii=False),)).fetchone()[0]

    def test_full_output_types_and_failure_semantics(self):
        for value in CASES:
            with self.subTest(value=value):
                self.assertEqual(outcome(value), outcome(self.project(value)))

    def test_large_unicode_histories_projection_bytes(self):
        huge = "\u5bb6\u5ead\U0001f69c\u00e9" * 30000
        value = {"unused_history": [huge] * 4, "orchestration": {"selected_agents": [{"unused": huge}] * 3, "skipped_agents": [huge] * 2, "expansion_history": [{"unused": huge}] * 4, "tier": "bounded"}, "agent_execution": {"stages": [{"agent": "research", "attempt": 2, "elapsed_seconds": 4, "unused_log": huge}] * 3, "backflow_events": [huge] * 3}, "owner_review_decisions": [{"unused": huge}] * 4, "review_packet": {"blocked_reason": "waiting", "unused_history": huge}}
        projected = self.project(value)
        self.assertEqual(outcome(value), outcome(projected))
        original_bytes, projected_bytes = self.db.execute("select octet_length(convert_to(%s::jsonb::text,'UTF8')), octet_length(convert_to(%s::jsonb::text,'UTF8'))", (json.dumps(value, ensure_ascii=False), json.dumps(projected, ensure_ascii=False))).fetchone()
        self.assertGreater(original_bytes, 8000000)
        self.assertLess(projected_bytes, 1024)
        self.assertLess(projected_bytes, original_bytes // 100)

    def test_actual_summary_query_preserves_order_status_and_500_limit(self):
        calls = []
        class Cursor:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def execute(self, sql): calls.append(sql)
            def fetchall(self): return []
        class Connection:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def cursor(self): return Cursor()
        # A fresh namespace prevents mocks leaking across tests.
        model = load()
        model["_database_url"] = lambda url: "synthetic"
        model["_connect"] = lambda *args: Connection()
        self.assertEqual(model["mission_status_summary"]()[1], 200)
        self.assertIn("order by created_at desc", calls[1])
        self.assertIn("limit 500", calls[1])
        self.db.execute("create temporary table dashboard_fixture(mission_id text,status text,metadata_json jsonb,created_at timestamptz,updated_at timestamptz) on commit drop")
        self.db.execute("insert into dashboard_fixture select 'M'||n, case when mod(n,2)=0 then 'done' else 'paused' end, jsonb_build_object('unused',repeat('x',100),'orchestration',jsonb_build_object('tier','bounded')), %s::timestamptz+n*interval '1 second', %s::timestamptz+n*interval '1 second' from generate_series(1,502) n", (NOW, NOW))
        actual = self.db.execute(calls[1].replace("public.charlie_missions", "pg_temp.dashboard_fixture")).fetchall()
        original = self.db.execute("select mission_id,status,metadata_json,created_at,updated_at from pg_temp.dashboard_fixture order by created_at desc limit 500").fetchall()
        self.assertEqual(len(actual), 500)
        self.assertEqual([r[0] for r in actual], [r[0] for r in original])
        self.assertEqual(MODEL["_orchestration_throughput_rows"](actual), MODEL["_orchestration_throughput_rows"](original))

if __name__ == "__main__":
    unittest.main()
