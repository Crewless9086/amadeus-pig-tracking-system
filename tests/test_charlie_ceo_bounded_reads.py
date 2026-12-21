"""Actual-source bounded-read tests; all DB/provider data are synthetic."""
import ast
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
PATHS = {"tools": "modules/charlie/private_tools.py", "executive": "modules/charlie/private_executive.py",
    "email": "modules/charlie/email_store.py", "admin": "modules/charlie/admin_work.py", "mission": "modules/charlie/mission_store.py",
    "bounded": "modules/oom_sakkie/bounded_postgres_read.py", "orders": "modules/orders/order_supabase_read.py",
    "farm": "modules/pig_weights/farm_supabase_read_service.py", "learning": "modules/sales/conversation_learning.py",
    "media": "modules/beacon/media_library.py", "campaign": "modules/sales/beacon_campaign.py", "workforce": "modules/beacon/workforce.py"}
SOURCES = {}
for name, relative in PATHS.items():
    path = ROOT / relative
    if not path.exists():
        path = ROOT.parent / "source_dependencies" / relative
    SOURCES[name] = path.read_text(encoding="utf-8")


def load(name, namespace, selected=None, constants=()):
    nodes = []
    for node in ast.parse(SOURCES[name]).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and (selected is None or node.name in selected): nodes.append(node)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in constants for t in node.targets): nodes.append(node)
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), PATHS[name], "exec"), namespace)
    return namespace


class GmailError(Exception): pass


class ControlledTimer:
    created = []
    def __init__(self, seconds, callback):
        self.seconds, self.callback, self.daemon = seconds, callback, False
        self.started = self.cancelled = self.joined = self.alive = False
        self.created.append(self)
    def start(self): self.started = True
    def cancel(self): self.cancelled = True
    def join(self, timeout=None): self.joined = True
    def is_alive(self): return self.alive
    def fire(self): self.callback()


class NativeCursor:
    def __init__(self, connection, name=None):
        self.connection, self.name, self.closed = connection, name, False
        self.last = ""; self.calls = []; self.description = [types.SimpleNamespace(name="value")]
    def execute(self, query, params=None): self.last = query; self.calls.append((query, params)); self.connection.statements.append((self.name, query, params))
    def fetchone(self):
        if "current_setting('transaction_read_only')" in self.last:
            return (321, "on", "repeatable read", *self.connection.caps)
        if "extract(epoch" in self.last:
            return (321, *self.connection.caps)
        if "current_setting('statement_timeout')::interval" in self.last:
            return (321, *(timedelta(milliseconds=v) for v in self.connection.caps))
        raise AssertionError("unexpected synthetic response shape")
    def fetchall(self): return list(self.connection.rows)
    def fetchmany(self, count): self.connection.fetch_counts.append(count); return list(self.connection.rows[:count])
    def __enter__(self): return self
    def __exit__(self, *args): self.closed = True; return False


class NativeConnection:
    def __init__(self):
        self.autocommit = False; self.closed = False; self.caps = (500, 200, 1000)
        self.info = types.SimpleNamespace(host="approved.local", dbname="owned", port=6543, user="owner",
            get_parameters=lambda: {"sslmode": "verify-full", "sslrootcert": "owned-ca"})
        self.pgconn = types.SimpleNamespace(ssl_in_use=True)
        self.rows = []; self.statements = []; self.cursors = []; self.fetch_counts = []
        self.entered = self.commits = self.rollbacks = self.closes = self.cancels = 0
        self.closed_event = threading.Event()
    def cursor(self, name=None):
        value = NativeCursor(self, name); self.cursors.append(value); return value
    def __enter__(self): self.entered += 1; return self
    def __exit__(self, kind, value, tb):
        if not self.closed:
            if kind is None: self.commits += 1
            else: self.rollbacks += 1
        self.close(); return False
    def close(self):
        if not self.closed: self.closes += 1
        self.closed = True; self.closed_event.set()
    def cancel_safe(self, timeout): self.cancels += 1


class Guard:
    def __init__(self): self.allowed = True; self.calls = 0
    def __call__(self): self.calls += 1; return self.allowed
    def remaining_seconds(self): return 80


class BoundedReadTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack(); self.addCleanup(self.stack.close)
        for target in ("builtins.open", "socket.socket", "subprocess.Popen", "subprocess.run", "urllib.request.urlopen"):
            self.stack.enter_context(patch(target, side_effect=AssertionError("forbidden_io:" + target)))
        ControlledTimer.created = []
        self.stack.enter_context(patch.object(threading, "Timer", ControlledTimer))
        self.connection = NativeConnection(); self.connect_calls = []
        psycopg = types.ModuleType("psycopg"); psycopg.Connection = NativeConnection
        def native_connect(url, **kwargs): self.connect_calls.append((url, kwargs)); return self.connection
        psycopg.connect = native_connect
        self.native = load("mission", {}, {"_connect"})
        self.email = load("email", {"contextmanager": contextlib.contextmanager, "GmailError": GmailError,
            "DATABASE_CA": Path("owned-ca"), "Event": threading.Event, "Timer": ControlledTimer,
            "_connect": self.native["_connect"], "_connection_target": lambda url: ("postgresql://approved.local/owned", {"host": "approved.local", "dbname": "owned"}, False)}, {"transaction"})
        self.bounded = load("bounded", {"threading": threading, "time": time, "os": os,
            "CONNECT_TIMEOUT_SECONDS": 3, "STATEMENT_TIMEOUT_MS": 3000, "LOCK_TIMEOUT_MS": 1000,
            "ROOTLINE_CONNECT_DEADLINE_SECONDS": 5, "_FALLBACK_CONNECT_SLOTS": threading.BoundedSemaphore(8)},
            {"RootlineConnectionDeadlineExceeded", "connect_bounded_postgres", "_connect_with_wall_clock_deadline", "_thread_bounded_connect"})
        tool_dict = ast.literal_eval(next(node.value for node in ast.parse(SOURCES["tools"]).body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "TOOL_FOR_INTENT" for t in node.targets)))
        self.executive = load("executive", {"datetime": datetime, "timezone": timezone, "json": json, "hashlib": hashlib,
            "re": __import__("re"), "TOOL_FOR_INTENT": tool_dict, "MAX_INITIAL_TOOLS": 5,
            "authority_for_intent": lambda name, *a, **k: {"allowed": name.startswith("read_")},
            "capability_metadata": lambda name: {"required_args": []}},
            {"build_executive_plan", "build_schedulable_read", "_subject", "_tool_args", "_goal"}, ("CEO_SCHEDULABLE_READ_RESOURCES", "_CEO_TARGET_ARGS"))
        self.tools = load("tools", {"TOOL_FOR_INTENT": tool_dict})
        modules = types.ModuleType("modules"); modules.__path__ = []
        charlie = types.ModuleType("modules.charlie"); charlie.__path__ = []
        oom = types.ModuleType("modules.oom_sakkie"); oom.__path__ = []
        telemetry = types.ModuleType("modules.telemetry"); telemetry.__path__ = []
        executive_module = types.ModuleType("modules.charlie.private_executive"); executive_module.build_schedulable_read = self.executive["build_schedulable_read"]
        email_module = types.ModuleType("modules.charlie.email_store"); email_module.transaction = self.email["transaction"]
        mission_module = types.ModuleType("modules.charlie.mission_store"); mission_module._connect = self.native["_connect"]
        bounded_module = types.ModuleType("modules.oom_sakkie.bounded_postgres_read"); bounded_module.connect_bounded_postgres = self.bounded["connect_bounded_postgres"]
        budget_module = types.ModuleType("modules.telemetry.rootline_cycle_budget"); budget_module.work_deadline = lambda: None; budget_module.remaining_seconds = lambda value: value
        self.modules = {"modules": modules, "modules.charlie": charlie, "modules.oom_sakkie": oom, "modules.telemetry": telemetry,
            "modules.charlie.private_executive": executive_module, "modules.charlie.email_store": email_module,
            "modules.charlie.mission_store": mission_module, "modules.oom_sakkie.bounded_postgres_read": bounded_module,
            "modules.telemetry.rootline_cycle_budget": budget_module, "psycopg": psycopg}
        self.stack.enter_context(patch.dict(sys.modules, self.modules))
        self.guard = Guard()

    def context(self, capability="read_core_status", resource="core_repository:Crewless9086/amadeus-pig-tracking-system"):
        scope = {"binding_id": "OWNER-1", "allowed_capabilities": [capability], "allowed_resource_ids": [resource], "allowed_goal_ids": ["GOAL-1"]}
        digest = hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        return {"binding_id": "OWNER-1", "ceo_worker_lease": {"binding_id": "OWNER-1", "lease_id": "lease-1", "policy_scope_sha256": digest},
            "model_calls_forbidden": True, "ceo_read_guard": self.guard, "ceo_read_capability": capability,
            "ceo_read_resource": resource, "ceo_read_command_id": "COMMAND-1", "ceo_read_subject_sha256": "a"*64,
            "ceo_read_db": {}, "ceo_read_scope": scope}

    def managed(self):
        connection = self.connection; cursor = connection.cursor()
        def forbidden_factory(_url): self.fail("borrowedutility_must_not_call_factory")
        forbidden_factory.owned_connection = connection; forbidden_factory.nonfinalizing = True
        scope = {"connection": connection, "cursor": cursor, "backend_pid": 321,
            "target": {"host": "approved.local", "dbname": "owned", "port": 6543, "user": "owner"},
            "effective_caps_ms": (500, 200, 1000), "guard": self.guard}
        return forbidden_factory, scope

    def test_explicit_managed_utility_has_no_acquisition_SET_or_parent_finalizer(self):
        factory, scope = self.managed()
        with self.email["transaction"](read_only=True, transaction_managed=True, connect_factory=factory, managed_scope=scope) as cursor:
            self.assertIs(cursor, scope["cursor"])
        self.assertEqual(self.connect_calls, [])
        self.assertEqual((self.connection.entered, self.connection.commits, self.connection.rollbacks, self.connection.closes), (0, 0, 0, 0))
        self.assertFalse(any(query.lower().lstrip().startswith("set") for _, query, _ in self.connection.statements))
        self.assertFalse(scope["cursor"].closed)
        for options in ({"transaction_managed": 1}, {"transaction_managed": False, "managed_scope": scope},
                        {"transaction_managed": True}, {"transaction_managed": True, "managed_scope": {}}):
            with self.subTest(options=tuple(options)):
                before = len(self.connect_calls)
                with self.assertRaises(GmailError):
                    with self.email["transaction"](read_only=True, connect_factory=factory, **options): self.fail("invalidmanagedyield")
                self.assertEqual(len(self.connect_calls), before)
        bad = {**scope, "backend_pid": 999}
        with self.assertRaises(GmailError):
            with self.email["transaction"](read_only=True, transaction_managed=True, connect_factory=factory, managed_scope=bad): self.fail("badPIDyield")

    def test_default_utility_branch_retains_original_acquisition_bootstrap_and_stricter_minima(self):
        with self.email["transaction"](read_only=True, repeatable_read=True) as cursor: pass
        self.assertEqual(self.connect_calls, [("postgresql://approved.local/owned", {"connect_timeout": 3})])
        self.assertIn("isolation level repeatable read read only", self.connection.statements[0][1])
        config = next(params for _, query, params in self.connection.statements if "select set_config" in query)
        self.assertEqual(config, ("500", "200", "1000"))
        self.assertEqual((self.connection.commits, self.connection.closes), (1, 1))

    def test_actual_adapter_owns_normal_connection_and_avoids_process_provider_and_model_paths(self):
        self.tools["runner_status"] = lambda *a, **k: self.fail("legacyprocessprobe")
        self.tools["delegate_to_agent"] = lambda *a, **k: self.fail("modeloragent")
        def summary(**kwargs):
            borrowed = kwargs["connect_factory"]
            self.assertTrue(borrowed.nonfinalizing)
            self.assertIs(borrowed.transaction_managed, True)
            self.assertIs(borrowed.ceo_managed_read, True)
            with borrowed("ignored-by-borrower") as connection: self.assertIs(connection, self.connection)
            return {"success": True, "counts": {"approved": 2}}, 200
        self.tools["mission_status_summary"] = summary
        value, code = self.tools["_execute_ceo_bounded_read"]("read_core_status", {}, self.context())
        self.assertEqual(code, 200); self.assertTrue(value["success"])
        self.assertEqual(value["ceo_read_transport"]["effective_caps_ms"], [500.0, 200.0, 1000.0])
        self.assertTrue(value["ceo_read_transport"]["connection_closed"])
        self.assertIsNone(value["ceo_read_transport"]["acquisition_worker_reaped"])
        self.assertFalse(value["native_verified_by_this_result"] if "native_verified_by_this_result" in value else value["ceo_read_transport"]["native_verified_by_this_result"])
        self.assertEqual(self.connect_calls, [("postgresql://approved.local/owned", {"connect_timeout": 3})])
        self.assertEqual((self.connection.entered, self.connection.commits, self.connection.closes), (1, 1, 1))
        self.assertTrue(all(timer.joined for timer in ControlledTimer.created))

    def test_owned_deadline_cancels_closes_and_returns_uncertainty(self):
        def read(*args):
            ControlledTimer.created[0].fire()
            return {"success": True, "summary": "late data must not be used"}, 200
        self.tools["_ceo_canonical_read"] = read
        value, code = self.tools["_execute_ceo_bounded_read"]("read_core_status", {}, self.context())
        self.assertEqual(code, 503); self.assertTrue(value["reconciliation_required"])
        self.assertEqual(self.connection.cancels, 1); self.assertTrue(self.connection.closed)
        self.assertIsNone(value["acquisition_worker_reaped"])

    def test_real_bounded_acquisition_abandons_late_connection_to_existing_utility_custody(self):
        release = threading.Event(); late = NativeConnection()
        def delayed(*args, **kwargs): release.wait(.5); return late
        with self.assertRaises(self.bounded["RootlineConnectionDeadlineExceeded"]):
            self.bounded["connect_bounded_postgres"](database_url="postgresql://approved.local/owned", connect=delayed, connect_deadline_seconds=.01)
        self.assertFalse(late.closed)
        release.set()
        self.assertTrue(late.closed_event.wait(.5))
        self.assertEqual(late.closes, 1)

    def test_named_server_cursor_sentinel_never_returns_truncated_business_inputs(self):
        for module in ("orders", "farm"):
            with self.subTest(module=module):
                connection = NativeConnection(); connection.rows = [(1,), (2,), (3,)]
                overflow = []
                @contextlib.contextmanager
                def borrowed(_url): yield connection
                borrowed.transaction_managed = True; borrowed.ceo_managed_read = True
                borrowed.ceo_max_rows = 2
                borrowed.ceo_cursor_name = lambda: "ceo_read_321_1"
                borrowed.ceo_overflow = lambda: overflow.append(True)
                ns = load(module, {"_connect": lambda connect_factory=None: connect_factory("ignored")}, {"_fetch_all"})
                query = "select value from public.fixed_canonical_source order by value"
                with self.assertRaisesRegex(ValueError, "row_scope_exceeded"):
                    ns["_fetch_all"](query, connect_factory=borrowed)
                self.assertEqual(connection.fetch_counts, [3]); self.assertEqual(connection.statements[0][0], "ceo_read_321_1")
                self.assertEqual(connection.statements[0][1], query)
                self.assertEqual(overflow, [True]); self.assertEqual(connection.entered + connection.closes + connection.commits + connection.rollbacks, 0)

        # A legacy canonical-input reader may catch its SQL failure and return
        # partial inputs. The parent sentinel flag must still prevent projection.
        package = types.ModuleType("modules.pig_weights"); package.__path__ = []
        farm = types.ModuleType("modules.pig_weights.farm_supabase_read_service")
        overflow.clear()
        def partial(connect_factory): connect_factory.ceo_overflow(); return {"source": "partial"}
        farm._get_allocation_input_rows_queries = partial
        business = types.ModuleType("modules.pig_weights.pig_weights_service")
        business.get_pig_allocation_readiness = lambda **kwargs: self.fail("businesslogic_after_sentinel")
        borrowed.ceo_overflowed = lambda: bool(overflow)
        with patch.dict(sys.modules, {"modules.pig_weights": package,
                "modules.pig_weights.farm_supabase_read_service": farm, "modules.pig_weights.pig_weights_service": business}):
            with self.assertRaisesRegex(ValueError, "row_scope_exceeded"):
                self.tools["_ceo_canonical_read"]("read_farm_status", {}, {"binding_id": "OWNER-1"}, connection.cursor(), borrowed, None)

    def test_retained_conversation_is_exact_bounded_and_never_claims_provider_freshness(self):
        now = datetime(2026, 12, 21, tzinfo=timezone.utc)
        self.connection.rows = [("EV-" + str(i), "123", str(i), "retained owner-bound facts", "retained reply", "retained next step", now) for i in range(13)]
        cursor = self.connection.cursor()
        value, code = self.tools["_ceo_canonical_read"]("read_sam_conversation", {"conversation_id": "123"}, {"binding_id": "OWNER-1"}, cursor, None, None)
        self.assertEqual((code, len(value["events"]), value["provider_freshness"], value["coverage_complete"]), (200, 12, "UNOBSERVED", False))
        self.assertTrue(value["more_retained_rows"])
        self.assertEqual(cursor.calls[0][1], {"conversation": "123", "binding": "OWNER-1"})
        self.assertIn("limit 13", cursor.calls[0][0].lower())
        self.assertIn("not a refreshed Chatwoot history", value["summary"])
        self.connection.rows = [("EV-X", "OTHER", "1", "", "", "", now)]
        with self.assertRaises(ValueError):
            self.tools["_ceo_canonical_read"]("read_sam_conversation", {"conversation_id": "123"}, {"binding_id": "OWNER-1"}, cursor, None, None)
        with self.assertRaisesRegex(ValueError, "fresh_provider_history"):
            self.executive["build_schedulable_read"]("Read the latest provider messages", {"type": "read_sam_conversation", "args": {"conversation_id": "123"}}, {}, binding_id="OWNER-1")

    def test_optional_read_apis_use_only_supplied_connection_and_preserve_parent_ownership(self):
        connection = self.connection
        @contextlib.contextmanager
        def borrowed(_label): yield connection
        fake_clean = lambda value, *a: str(value or "")
        learning = load("learning", {"os": os, "DATABASE_URL_ENV": "UNUSED", "_clean": fake_clean,
            "AUTHORITY_FLAGS": {}, "summarize_sales_conversation_learning": lambda rows: {}},
            {"list_sales_conversation_learning_events"})
        value, code = learning["list_sales_conversation_learning_events"](database_url="owned-label", connect_factory=borrowed)
        self.assertEqual((value["success"], code), (True, 200))
        media = load("media", {"_approval_status_or_blank": fake_clean, "_media_type_or_blank": fake_clean,
            "_database_url": lambda url: url, "AUTHORITY_FLAGS": {}, "_asset_counts": lambda rows: {},
            "beacon_media_storage_policy": lambda: {}}, {"list_beacon_media_assets"})
        value, code = media["list_beacon_media_assets"](database_url="owned-label", connect_factory=borrowed)
        self.assertEqual((value["success"], code), (True, 200))
        campaign = load("campaign", {"os": os, "DATABASE_URL_ENV": "UNUSED", "_clean_text": fake_clean,
            "MANUAL_POST_AUTHORITY_FLAGS": {}, "PERFORMANCE_AUTHORITY_FLAGS": {},
            "manual_post_evidence_policy": lambda: {}, "facebook_posting_policy": lambda: {},
            "_facebook_execution_authority": lambda enabled: {}},
            {"list_beacon_manual_post_evidence", "list_beacon_campaign_performance_events", "list_beacon_facebook_post_execution_events"})
        for name in ("list_beacon_manual_post_evidence", "list_beacon_campaign_performance_events", "list_beacon_facebook_post_execution_events"):
            value, code = campaign[name](database_url="owned-label", connect_factory=borrowed)
            self.assertEqual((value["success"], code), (True, 200))
        calls = []
        def source(label, result):
            def read(**kwargs):
                self.assertIs(kwargs["connect_factory"], borrowed)
                calls.append(label); return result, 200
            return read
        workforce = load("workforce", {"ThreadPoolExecutor": lambda **kw: self.fail("borrowedfanout"),
            "list_beacon_media_assets": source("media", {"assets": [], "counts": {}}),
            "list_beacon_manual_post_evidence": source("manual", {"manual_post_events": []}),
            "list_beacon_campaign_performance_events": source("performance", {"performance_events": []}),
            "list_beacon_facebook_post_execution_events": source("execution", {"execution_events": []}),
            "facebook_posting_policy": lambda: {}}, {"beacon_workforce_scorecard"})
        value = workforce["beacon_workforce_scorecard"](database_url="owned-label", connect_factory=borrowed)
        self.assertTrue(value["success"])
        self.tools["beacon_workforce_scorecard"] = workforce["beacon_workforce_scorecard"]
        result, code = self.tools["_ceo_canonical_read"]("read_beacon_status", {}, {}, connection.cursor(), borrowed, None)
        self.assertEqual(code, 200); self.assertTrue(result["success"])
        self.assertEqual(calls, ["media", "manual", "performance", "execution"] * 2)
        self.assertEqual(self.connect_calls, [])
        self.assertEqual((connection.entered, connection.commits, connection.rollbacks, connection.closes), (0, 0, 0, 0))

    def test_admin_managed_passthrough_never_reenters_parent_connection(self):
        path = ROOT / PATHS["admin"]
        source = SOURCES["admin"]
        def item(row): return {"work_item_id": row[0]}
        admin = load("admin", {"contextmanager": contextlib.contextmanager, "WORK_ID": __import__("re").compile(r"AWI-[A-F0-9]{20}\Z"),
            "ITEM_COLUMNS": "work_item_id", "_item": item, "_summary": lambda rows, **kwargs: "retained", "_connect": lambda *a: self.fail("legacyconnection"),
            "_database_url": lambda url: self.fail("legacysecretlookup")}, {"_work_read_cursor", "list_work_items", "get_work_item"})
        factory, scope = self.managed()
        value, code = admin["list_work_items"]("OWNER-1", database_url="owned-label", connect_factory=factory,
            read_bounded=True, transaction_managed=True, managed_scope=scope)
        self.assertEqual(code, 200); self.assertTrue(value["success"])
        self.assertEqual((self.connection.entered, self.connection.commits, self.connection.rollbacks, self.connection.closes), (0, 0, 0, 0))
        self.assertFalse(any(query.lower().lstrip().startswith("set") for _, query, _ in self.connection.statements))
        self.assertEqual(self.connect_calls, [])

    def test_legacy_managed_factories_do_not_require_ceo_portal_attributes(self):
        query = "select value from public.fixed_canonical_source order by value"
        for module in ("orders", "farm"):
            with self.subTest(module=module):
                connection = NativeConnection(); connection.rows = [(1,), (2,), (3,)]
                @contextlib.contextmanager
                def managed(_url): yield connection
                managed.transaction_managed = True
                ns = load(module, {"_connect": lambda connect_factory=None: connect_factory("ignored"),
                    "farm_supabase_reads_available": lambda: False,
                    "supabase_order_reads_available": lambda: False}, {"_fetch_all"})
                result = ns["_fetch_all"](query, connect_factory=managed)
                self.assertEqual(result, [{"value": 1}, {"value": 2}, {"value": 3}])
                self.assertEqual(connection.fetch_counts, [])
                self.assertTrue(all(name is None for name, _query, _params in connection.statements))
                self.assertEqual([sql for _name, sql, _params in connection.statements],
                    ["set transaction read only", query] if module == "orders" else [query])
                self.assertEqual(connection.entered + connection.closes + connection.commits + connection.rollbacks, 0)

    def test_ceo_marker_requires_exact_transaction_ownership_before_acquisition(self):
        for module in ("orders", "farm"):
            for ownership in (None, False, 1, "true"):
                with self.subTest(module=module, ownership=ownership):
                    calls = []
                    def borrowed(_url): self.fail("unowned_factory_must_not_be_entered")
                    borrowed.ceo_managed_read = True
                    borrowed.transaction_managed = ownership
                    borrowed.ceo_max_rows = 2
                    borrowed.ceo_cursor_name = lambda: "ceo_read_321_1"
                    def acquire(connect_factory=None):
                        calls.append(True); self.fail("unowned_connection_must_not_be_acquired")
                    ns = load(module, {"_connect": acquire,
                        "farm_supabase_reads_available": lambda: False,
                        "supabase_order_reads_available": lambda: False}, {"_fetch_all"})
                    with self.assertRaisesRegex(ValueError, "ceo_fixed_read_scope_required"):
                        ns["_fetch_all"]("select value from public.fixed_canonical_source", connect_factory=borrowed)
                    self.assertEqual(calls, [])

    def test_ceo_tagged_success_keeps_named_portal_and_parent_ownership(self):
        query = "select value from public.fixed_canonical_source order by value"
        for module in ("orders", "farm"):
            with self.subTest(module=module):
                connection = NativeConnection(); connection.rows = [(1,), (2,)]
                @contextlib.contextmanager
                def borrowed(_url): yield connection
                borrowed.transaction_managed = True; borrowed.ceo_managed_read = True
                borrowed.ceo_max_rows = 2
                borrowed.ceo_cursor_name = lambda: "ceo_read_321_1"
                ns = load(module, {"_connect": lambda connect_factory=None: connect_factory("ignored")}, {"_fetch_all"})
                self.assertEqual(ns["_fetch_all"](query, connect_factory=borrowed), [{"value": 1}, {"value": 2}])
                self.assertEqual(connection.fetch_counts, [3])
                self.assertEqual(connection.statements, [("ceo_read_321_1", query, ())])
                self.assertEqual(connection.entered + connection.closes + connection.commits + connection.rollbacks, 0)

    def test_business_bundle_cannot_bypass_an_unqualified_child_resource(self):
        context = self.context("read_business_status", "business_portfolio:amadeus")
        value, code = self.tools["_execute_ceo_bounded_read"]("read_business_status", {}, context)
        self.assertEqual(code, 403); self.assertFalse(value["success"])
        self.assertEqual(self.connect_calls, [])


if __name__ == "__main__": unittest.main(verbosity=2)
