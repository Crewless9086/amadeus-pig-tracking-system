"""Actual owned-native conditions transaction, with the canonical INSERT guard."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import threading
import time

import psycopg
from psycopg.types.json import Jsonb
import pytest

from tests.test_rootline_no_send_preparation_postgres import (
    isolated_database, DATABASE_URL, connect, bounded, cycle, executions as store)
from tests.test_rootline_continuous_borehole import snapshot

pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="explicit disposable PostgreSQL URL required")


def open_conditions(**kwargs):
    return bounded.connect_bounded_rootline_postgres(database_url=DATABASE_URL,
        read_only=False, read_committed=True, reuse_local_settings=True,
        native_begin_read_committed=True, local_settings_profile="borehole_conditions", **kwargs)


def body(**changes):
    stamp = datetime.now(timezone.utc)
    return dict(weather_snapshot=snapshot(stamp), protection_safe=True,
        protection_evidence={"safe": True}) | changes


def assess(**changes):
    return store.rootline_irrigation_execution_store("assess_borehole_conditions", body(**changes))


def trace_native(monkeypatch, *, default="serializable"):
    native_connect, native_execute = psycopg.connect, psycopg.Cursor.execute
    clients, sql = [], []
    def acquire(*args, **kwargs):
        kwargs["options"] = kwargs.get("options", "") + " -c default_transaction_isolation=" + default
        raw = native_connect(*args, **kwargs)
        clients.append(raw)
        return raw
    def execute(cursor, statement, params=None, **kwargs):
        sql.append((cursor.connection, statement, params))
        return native_execute(cursor, statement, params, **kwargs)
    monkeypatch.setattr(psycopg, "connect", acquire)
    monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    return clients, sql, native_connect


@pytest.mark.parametrize("legacy", [False, True])
def test_production_conditions_path_exact_sql_count_and_new_owned_connection(monkeypatch, legacy):
    clients, sql, native_connect = trace_native(monkeypatch)
    original = bounded.connect_bounded_rootline_postgres
    if legacy:
        def injected(**kwargs):
            return original(**kwargs, connect=psycopg.connect)
        monkeypatch.setattr(bounded, "connect_bounded_rootline_postgres", injected)
    with cycle.cycle_budget(deadline=time.monotonic()+20):
        first, second = assess(), assess(protection_safe=False)
    assert len(clients) == 2 and clients[0] is not clients[1]
    assert all(type(raw) is psycopg.Connection and raw.closed for raw in clients)
    assert [raw.isolation_level for raw in clients] == ([None, None] if legacy else
        [psycopg.IsolationLevel.READ_COMMITTED]*2)
    assert [first["state_generation"], second["state_generation"]] == [1, 2]
    assert second["stop_required"] and not second["start_eligible"]
    for raw in clients:
        calls = [(statement, params) for owner, statement, params in sql if owner is raw]
        assert len(calls) == (14 if legacy else 6)
        business = [(s, p) for s, p in calls if hashlib.sha256(s.encode()).hexdigest()
            in bounded._ROOTLINE_CONDITIONS_SQL_SHA256]
        assert len(business) == 5
        assert business[0] == ("select pg_advisory_xact_lock(%s)", (1874320911,))
        assert business[1] == ("select clock_timestamp()", None)
        assert "state_generation" in business[2][0]
        assert business[3][1] == (store.EVENT_SOURCE, sorted(store._BOREHOLE_STATE_ACTIONS))
        assert "limit" not in business[3][0].lower()
        assert business[4][0].startswith("insert into")
    with native_connect(DATABASE_URL) as verify:
        rows = verify.execute("select review_json->'rootline_execution' from "
            "public.sam_live_stock_conversation_review_events order by created_at,review_event_id").fetchall()
    assert len(rows) == 2
    assert [row[0]["state_generation"] for row in rows] == [1, 2]


def test_no_cycle_actual_native_keeps_original_conditions_setup(monkeypatch):
    clients, sql, _ = trace_native(monkeypatch)
    result = assess()
    assert result["state_generation"] == 1
    assert len(sql) == 9 and clients[0].isolation_level is None and clients[0].closed
    assert sql[0][1] == "set transaction isolation level read committed"


def test_native_conditions_acknowledges_readwrite_rc_and_local_settings_each_transaction():
    with cycle.cycle_budget(deadline=time.monotonic()+20), open_conditions() as connection:
        raw = connection._connection
        for index in range(3):
            if index:
                with pytest.raises(RuntimeError, match="isolation_unproven"):
                    connection.execute("select clock_timestamp()")
                connection.configure_transaction_timeouts(3000, 1000, read_committed=True)
            assert raw.execute("select current_setting('transaction_isolation'),"
                "current_setting('transaction_read_only'),current_setting('statement_timeout'),"
                "current_setting('lock_timeout')").fetchone() == ("read committed", "off", "3s", "1s")
            connection.execute("select clock_timestamp()").fetchone()
            connection.commit() if index != 1 else connection.rollback()
    assert raw.closed


@pytest.mark.parametrize("statement", ["select 1", "select clock_timestamp();",
    "select set_config('statement_timeout','0',true)"])
def test_conditions_unknown_sql_rejected_before_execution_and_poisoned(monkeypatch, statement):
    _, sql, _ = trace_native(monkeypatch)
    with cycle.cycle_budget(deadline=time.monotonic()+20), open_conditions() as connection:
        before = len(sql)
        with pytest.raises(RuntimeError, match="sql_contract_changed"):
            connection.execute(statement)
        assert len(sql) == before
        with pytest.raises(RuntimeError, match="ownership_lost"):
            connection.execute("select clock_timestamp()")


def test_private_profile_does_not_admit_conditions_selects():
    with cycle.cycle_budget(deadline=time.monotonic()+20), bounded.connect_bounded_rootline_postgres(
            database_url=DATABASE_URL, read_only=False, read_committed=True,
            reuse_local_settings=True, native_begin_read_committed=True) as connection:
        with pytest.raises(RuntimeError, match="sql_contract_changed"):
            store._latest_borehole_conditions(connection.cursor())


@pytest.mark.parametrize("route", ["connection", "cursor", "cursor.connection", "info", "transaction"])
def test_conditions_raw_alias_invalidates_custody_permanently(route):
    with cycle.cycle_budget(deadline=time.monotonic()+20), open_conditions() as connection:
        cursor = connection.cursor()
        if route == "connection": _ = connection.connection
        elif route == "cursor": _ = cursor.cursor
        elif route == "cursor.connection": _ = cursor.connection
        elif route == "info": _ = connection.info
        else:
            with connection.transaction(): pass
        with pytest.raises(RuntimeError, match="ownership_lost"):
            cursor.execute("select clock_timestamp()")
        with pytest.raises(RuntimeError, match="ownership_lost"):
            connection.configure_transaction_timeouts(3000, 1000, read_committed=True)


def test_conditions_tighter_deadline_installs_smaller_guard(monkeypatch):
    _, sql, _ = trace_native(monkeypatch)
    with cycle.cycle_budget(deadline=time.monotonic()+20), open_conditions() as connection:
        with cycle.cycle_budget(deadline=time.monotonic()+.4):
            before = len(sql)
            connection.execute("select clock_timestamp()").fetchone()
            calls = [s for _, s, _ in sql[before:]]
            assert calls[0].startswith("set local statement_timeout=")
            assert calls[-1] == "select clock_timestamp()"
            assert 0 < connection._installed_timeout < 400
        assert connection._installed_timeout < 400


@pytest.mark.parametrize("failure", ["wrong_ack", "wrong_native_intent", "after_insert"])
def test_conditions_failure_never_falls_back_and_rolls_back(monkeypatch, failure):
    clients, sql, native_connect = trace_native(monkeypatch)
    if failure == "wrong_ack":
        original = psycopg.Cursor.fetchone
        def fetch(cursor):
            row = original(cursor)
            return ("3s", "1s", "serializable") if row in {("3000", "1000", "read committed"), ("3s", "1s", "read committed")} else row
        monkeypatch.setattr(psycopg.Cursor, "fetchone", fetch)
    elif failure == "wrong_native_intent":
        original = psycopg.Connection.isolation_level
        monkeypatch.setattr(psycopg.Connection, "isolation_level", property(original.fget,
            lambda conn, value: original.fset(conn, psycopg.IsolationLevel.SERIALIZABLE)))
    else:
        original = store._insert_managed_event
        def inserted(*args):
            original(*args)
            raise RuntimeError("synthetic post-insert failure")
        monkeypatch.setattr(store, "_insert_managed_event", inserted)
    with cycle.cycle_budget(deadline=time.monotonic()+20), pytest.raises(RuntimeError):
        assess()
    assert len(clients) == 1 and clients[0].closed
    assert not any(s == "set transaction isolation level read committed" for _, s, _ in sql)
    with native_connect(DATABASE_URL) as verify:
        assert verify.execute("select count(*) from public.sam_live_stock_conversation_review_events").fetchone() == (0,)


def test_conditions_insert_trigger_retains_settings_and_rejection_rollback(monkeypatch):
    with connect() as db:
        guard = db.execute("select p.proconfig,md5(p.prosrc),t.tgenabled from pg_trigger t "
            "join pg_proc p on p.oid=t.tgfoid where t.tgrelid="
            "'public.sam_live_stock_conversation_review_events'::regclass and not t.tgisinternal and t.tgtype & 4 = 4").fetchall()
        assert guard == [(None, "31b5a6e0055d758311b3ce911537b2d5", "O")]
    clients, _, native_connect = trace_native(monkeypatch)
    original = store._insert_managed_event
    observed = []
    def check_settings(cursor, *args):
        result = original(cursor, *args)
        # Test-only native readback, intentionally excluded from SQL-count test.
        observed.append(clients[-1].execute("select current_setting('statement_timeout'),"
            "current_setting('lock_timeout'),current_setting('transaction_isolation')").fetchone())
        return result
    monkeypatch.setattr(store, "_insert_managed_event", check_settings)
    with cycle.cycle_budget(deadline=time.monotonic()+20):
        assert assess()["success"]
        with pytest.raises(psycopg.errors.RaiseException):
            assess(protection_evidence={"reason": "SYNTHETIC-SUPERSEDED-PIG-1"})
    assert observed == [("3s", "1s", "read committed")]
    assert all(raw.closed for raw in clients)
    with native_connect(DATABASE_URL) as verify:
        assert verify.execute("select count(*) from public.sam_live_stock_conversation_review_events").fetchone() == (1,)


def test_conditions_full_history_malformed_row_is_not_omitted():
    with connect() as db:
        db.execute("insert into public.sam_live_stock_conversation_review_events"
            "(review_event_id,event_source,review_json) values('synthetic-malformed',%s,%s)",
            (store.EVENT_SOURCE, Jsonb({"rootline_execution": {"action": [], "execution_id": "old"}})))
    with cycle.cycle_budget(deadline=time.monotonic()+20), pytest.raises(store.RootlineExecutionStoreUnavailable):
        assess()
    with connect() as db:
        assert db.execute("select count(*) from public.sam_live_stock_conversation_review_events").fetchone() == (1,)


def test_conditions_higher_generation_wins_over_newer_created_timestamp():
    stamp = datetime.now(timezone.utc)
    with connect() as db:
        for generation, created, hold in ((10, stamp, False), (11, stamp-timedelta(minutes=1), True)):
            value = {"action": "record_borehole_condition_state", "state_generation": generation,
                "opportunity_id": "synthetic-same-opportunity", "rain_hold": hold,
                "last_rain_at": stamp.isoformat(),
                "next_rain_assessment_at": (stamp+timedelta(hours=1)).isoformat()}
            db.execute("insert into public.sam_live_stock_conversation_review_events"
                "(review_event_id,event_source,review_json,created_at) values(%s,%s,%s,%s)",
                ("synthetic-generation-"+str(generation),store.EVENT_SOURCE,
                    Jsonb({"rootline_execution": value}), created))
    with cycle.cycle_budget(deadline=time.monotonic()+20):
        result = assess()
    assert result["state_generation"] == 12 and result["rain_hold"] is True
    assert result["opportunity_id"] == "synthetic-same-opportunity"
    assert result["last_rain_at"] == stamp.isoformat()


def test_conditions_lock_serializes_actual_concurrent_generations(monkeypatch):
    first_read, second_lock, release = threading.Event(), threading.Event(), threading.Event()
    original_latest, original_execute = store._latest_borehole_conditions, psycopg.Cursor.execute
    visits = []
    def latest(cursor):
        prior = original_latest(cursor)
        visits.append(prior)
        if len(visits) == 1:
            first_read.set()
            assert release.wait(2)
        return prior
    def execute(cursor, statement, params=None, **kwargs):
        if statement == "select pg_advisory_xact_lock(%s)" and first_read.is_set():
            second_lock.set()
        return original_execute(cursor, statement, params, **kwargs)
    monkeypatch.setattr(store, "_latest_borehole_conditions", latest)
    monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    def run():
        with cycle.cycle_budget(deadline=time.monotonic()+20): return assess()
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(run)
        try:
            assert first_read.wait(2)
            second = workers.submit(run)
            assert second_lock.wait(2)
            assert len(visits) == 1
        finally:
            release.set()
        results = [first.result(3), second.result(3)]
    assert [r["state_generation"] for r in results] == [1, 2]
    assert results[0]["opportunity_id"] == results[1]["opportunity_id"]
    assert datetime.fromisoformat(results[1]["assessed_at"]) >= datetime.fromisoformat(results[0]["assessed_at"])


@pytest.mark.parametrize("short_budget", [False, True])
def test_conditions_lock_wait_is_bounded_and_failed_assessment_never_writes(short_budget):
    with connect() as blocker:
        blocker.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
        started = time.monotonic()
        with cycle.cycle_budget(deadline=started+(.3 if short_budget else 20)):
            with pytest.raises((psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled,
                    cycle.RootlineCycleDeadlineExceeded)):
                assess()
        assert time.monotonic()-started < (1 if short_budget else 2)
    with connect() as verify:
        assert verify.execute("select count(*) from public.sam_live_stock_conversation_review_events").fetchone() == (0,)
