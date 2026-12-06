"""Closed conditions scope and original pre-mutation fallbacks, without network."""
import ast
from datetime import datetime, timezone
import hashlib
import inspect
import json
import time
from types import SimpleNamespace

import pytest
from psycopg.pq import TransactionStatus
from modules.oom_sakkie import bounded_postgres_read as bounded
from modules.telemetry import rootline_cycle_budget as cycle
from modules.telemetry import rootline_irrigation_execution_store as store


def sql_literals(function):
    tree = ast.parse(inspect.getsource(function))
    result = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        index = (0 if isinstance(node.func, ast.Attribute) and node.func.attr == "execute"
            else 1 if isinstance(node.func, ast.Name)
            and node.func.id == "_borehole_inventory_query" else None)
        if index is not None and len(node.args) > index and isinstance(node.args[index], ast.Constant):
            result.append(node.args[index].value)
    return result


def test_conditions_profile_is_exact_five_existing_sql_statements():
    statements = sum((sql_literals(f) for f in (store._assess_borehole_conditions,
        store._latest_borehole_conditions, store._borehole_state_rows,
        store._insert_managed_event)), [])
    assert len(statements) == 5
    hashes = {hashlib.sha256(sql.encode()).hexdigest() for sql in statements}
    assert hashes == bounded._ROOTLINE_CONDITIONS_SQL_SHA256
    assert len(bounded._ROOTLINE_PRIVATE_SQL_SHA256) == 10
    assert len(hashes - bounded._ROOTLINE_PRIVATE_SQL_SHA256) == 2
    assert "a5dc0392afb38780a2ef73a445b0bc3d91898857d14410bc4ead595845cd52c0" not in hashes


class RecordingConnection:
    def __init__(self):
        self.sql = []
        self.events = []
        self.info = SimpleNamespace(transaction_status=TransactionStatus.INTRANS)
        self.closed = False
        self.committed = self.rolled_back = False

    def cursor(self):
        parent = self
        class Cursor:
            rowcount = 1
            def execute(self, sql, params=None):
                parent.sql.append((sql, params))
                self.sql = sql
                if sql.startswith("insert into"):
                    parent.events.append(json.loads(params[-1])["rootline_execution"])
                return self
            def fetchone(self):
                if "transaction_isolation" in self.sql:
                    return ("read committed",)
                if "clock_timestamp" in self.sql:
                    return (datetime.now(timezone.utc),)
                return None
            def fetchall(self): return []
            def close(self): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
        return Cursor()

    def rollback(self): self.rolled_back = True
    def close(self): self.closed = True
    def __enter__(self): return self
    def __exit__(self, kind, *args):
        self.rolled_back = kind is not None
        self.committed = kind is None
        self.close()


@pytest.mark.parametrize("in_cycle", [False, True])
def test_non_native_full_conditions_path_uses_original_setup_and_guards(monkeypatch, in_cycle):
    from contextlib import nullcontext
    import psycopg
    raw = RecordingConnection()
    monkeypatch.setenv("DATABASE_URL", "synthetic-never-connected")
    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: raw)
    with cycle.cycle_budget(deadline=time.monotonic()+20) if in_cycle else nullcontext():
        result = store.rootline_irrigation_execution_store("assess_borehole_conditions", {
            "protection_safe": False})
    sql = [row[0] for row in raw.sql]
    assert sql[:4] == ["set transaction isolation level read committed",
        "set local statement_timeout='3000ms'", "set local lock_timeout='1000ms'",
        "select current_setting('transaction_isolation')"]
    assert len(sql) == (14 if in_cycle else 9)
    assert result["state_generation"] == 1 and result["stop_required"] is True
    assert raw.events[0]["action"] == "record_borehole_condition_state"
    assert raw.closed and raw.committed and not raw.rolled_back
    assert not hasattr(raw, "isolation_level")


@pytest.mark.parametrize("changes", [
    {"local_settings_profile": "unknown"}, {"native_begin_read_committed": False},
    {"read_only": True}, {"read_committed": False}, {"reuse_local_settings": False},
])
def test_invalid_conditions_scope_fails_before_acquisition(monkeypatch, changes):
    import psycopg
    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: pytest.fail("must not acquire"))
    args = dict(database_url="synthetic", read_only=False, read_committed=True,
        reuse_local_settings=True, native_begin_read_committed=True,
        local_settings_profile="borehole_conditions")
    with pytest.raises(ValueError):
        bounded.connect_bounded_rootline_postgres(**(args | changes))
