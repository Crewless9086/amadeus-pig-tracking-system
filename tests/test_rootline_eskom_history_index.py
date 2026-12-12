"""Eskom's full history stays exact while its bounded read gains a device index.

The PostgreSQL tests require an explicitly named, isolated local/CI fixture DB.
They never load dotenv or accept a remote production endpoint.
"""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb
import pytest

from modules.telemetry import rootline_irrigation_execution_store as store
from scripts import rootline_accounting_index as index

SOURCE = "rootline_irrigation_execution"
NOW = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
REFERENCE = """select review_json->'rootline_execution'
    from public.sam_live_stock_conversation_review_events
    where event_source=%s and review_json->'rootline_execution'->>'device_key'=%s
      and review_json->'rootline_execution'->>'action' in
          ('claim_eskom_before_command','claim_eskom_dispatch','record_eskom_command_outcome','record_eskom_completed')
    order by created_at,review_event_id"""
LOCKED_REFERENCE = """select review_json->'rootline_execution'
    from public.sam_live_stock_conversation_review_events
    where event_source=%s and review_json->'rootline_execution'->>'device_key'=%s
    order by created_at,review_event_id"""
ACTIONS = ("claim_eskom_before_command", "claim_eskom_dispatch",
           "record_eskom_command_outcome", "record_eskom_completed")
SQL_PATH = Path(__file__).parents[1] / "supabase/migrations" / (index.ESKOM_MIGRATION_ID + ".sql")


def _validate_fixture_url(value):
    # libpq ambient settings can override a URI or select a different CA/service.
    if any(name.upper().startswith("PG") for name in os.environ):
        raise ValueError("ambient_libpq_environment_forbidden")
    parsed = urlsplit(value)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query = dict(pairs)
    if (parsed.scheme != "postgresql" or parsed.hostname not in {"localhost", "127.0.0.1"}
            or parsed.username != "postgres" or parsed.fragment
            or (parsed.port, parsed.path) not in {
                (55502, "/rootline_eskom_dec10_test"),
                (5432, "/rootline_eskom_history_test")}
            or len(query) != len(pairs)
            or set(query) - {"hostaddr", "sslmode", "sslrootcert", "connect_timeout"}
            or ("hostaddr" in query and query["hostaddr"] != "127.0.0.1")):
        raise ValueError("explicit_disposable_eskom_target_required")
    return parsed.path[1:]


def _connect():
    value = os.environ.get("ROOTLINE_ESKOM_HISTORY_TEST_DATABASE_URL", "")
    database = _validate_fixture_url(value)
    connection = psycopg.connect(value, connect_timeout=3)
    try:
        row = connection.execute("select current_database(),current_user,host(inet_server_addr()),inet_server_port()").fetchone()
        local = row[2:] == ("127.0.0.1", urlsplit(value).port)
        ci = (os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_JOB") == "render-migration-rail"
              and row[3] == 5432 and ipaddress.ip_address(row[2]) in ipaddress.ip_network("172.16.0.0/12"))
        if row[:2] != (database, "postgres") or not (local or ci):
            raise ValueError("disposable_eskom_server_identity_mismatch")
        connection.execute("set statement_timeout='3s'")
        connection.execute("set lock_timeout='1s'")
        connection.commit()
        return connection
    except BaseException:
        connection.close()
        raise


@pytest.fixture
def db():
    if not os.environ.get("ROOTLINE_ESKOM_HISTORY_TEST_DATABASE_URL"):
        pytest.skip("explicit disposable Eskom history PostgreSQL required")
    # This named fixture DB is exclusive to this module. No other DB is touched.
    with _connect() as connection:
        connection.execute("create schema if not exists app_private")
        connection.execute("create table if not exists app_private.migration_log(migration_id text primary key,description text not null)")
        connection.execute("drop table if exists public.sam_live_stock_conversation_review_events")
        connection.execute((Path(__file__).parents[1] / "supabase/migrations/202607070001_create_sam_live_stock_conversation_review_events.sql").read_text(encoding="utf-8"))
        connection.execute("create index if not exists idx_sam_review_source_created on public.sam_live_stock_conversation_review_events(event_source,created_at desc,review_event_id)")
        connection.execute("drop index if exists public." + index.ESKOM_INDEX_NAME)
        connection.execute("drop index if exists public." + index.ESKOM_COMPLETED_INDEX_NAME)
        connection.execute("truncate public.sam_live_stock_conversation_review_events,app_private.migration_log")
    try:
        yield _connect
    finally:
        with _connect() as connection:
            connection.execute("drop index if exists public." + index.ESKOM_INDEX_NAME)
            connection.execute("drop index if exists public." + index.ESKOM_COMPLETED_INDEX_NAME)
            connection.execute("truncate public.sam_live_stock_conversation_review_events,app_private.migration_log")


def _add(connection, rows, source=SOURCE):
    with connection.cursor() as cursor:
        cursor.executemany("insert into public.sam_live_stock_conversation_review_events(review_event_id,event_source,created_at,review_json) values(%s,%s,%s,%s)",
            [(identity, source, at, Jsonb({"rootline_execution": payload}))
             for identity, at, payload in rows])


def _build_indexes(connection):
    for name, definition, create, _error in index._contracts(index.ESKOM_MIGRATION_ID):
        connection.execute(create.replace(" CONCURRENTLY", ""))
        assert connection.execute("select pg_get_indexdef(%s::regclass)", ("public." + name,)).fetchone()[0] == definition


def test_query_delta_only_adds_exact_source_predicate_and_no_limit():
    assert " ".join(store._ESKOM_HISTORY_SQL.replace(" and event_source='" + SOURCE + "'", "").split()) == " ".join(REFERENCE.split())
    assert "limit" not in store._ESKOM_HISTORY_SQL.lower()
    assert " ".join(store._ESKOM_LOCKED_HISTORY_SQL.replace(" and event_source='" + SOURCE + "'", "").split()) == " ".join(LOCKED_REFERENCE.split())


@pytest.mark.parametrize("value", [
    "postgresql://postgres@db.example.com:55502/rootline_eskom_dec10_test",
    "postgresql://postgres@localhost:55502/production",
    "postgresql://postgres@localhost:55502/rootline_eskom_dec10_test?hostaddr=8.8.8.8",
    "postgresql://postgres@localhost:55502/rootline_eskom_dec10_test?service=production",
    "postgresql://postgres@localhost:55502/rootline_eskom_dec10_test?options=-csearch_path=public",
    "postgresql://postgres@localhost:55502/rootline_eskom_dec10_test?hostaddr=127.0.0.1&hostaddr=8.8.8.8",
])
def test_fixture_guard_rejects_redirects_before_connect(value, monkeypatch):
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: pytest.fail("must not connect"))
    monkeypatch.setenv("ROOTLINE_ESKOM_HISTORY_TEST_DATABASE_URL", value)
    with pytest.raises(ValueError):
        _connect()


def test_fixture_guard_rejects_ambient_libpq_before_connect(monkeypatch):
    monkeypatch.setenv("PGSERVICE", "production")
    monkeypatch.setenv("ROOTLINE_ESKOM_HISTORY_TEST_DATABASE_URL", "postgresql://postgres@localhost:55502/rootline_eskom_dec10_test")
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: pytest.fail("must not connect"))
    with pytest.raises(ValueError, match="ambient_libpq"):
        _connect()


def test_verification_only_sql_matches_closed_contract():
    text = SQL_PATH.read_text(encoding="utf-8")
    assert index.ESKOM_EXPECTED_DEFINITION.replace("'", "''") in text
    assert index.ESKOM_COMPLETED_EXPECTED_DEFINITION.replace("'", "''") in text
    assert index.ESKOM_DESCRIPTION in text
    assert all(field in text for field in ("indisvalid", "indisready", "indislive"))
    assert index._contracts(index.ESKOM_MIGRATION_ID) == ((index.ESKOM_INDEX_NAME,
        index.ESKOM_EXPECTED_DEFINITION, index.ESKOM_CREATE_SQL,
        "rootline_eskom_device_history_index"), (index.ESKOM_COMPLETED_INDEX_NAME,
        index.ESKOM_COMPLETED_EXPECTED_DEFINITION, index.ESKOM_COMPLETED_CREATE_SQL,
        "rootline_eskom_completion_index"))
    # Executable DDL is exclusively the existing reviewed concurrent preparer.
    import re
    stripped = re.sub(r"'(?:''|[^'])*'", "''", text)
    assert "CREATE INDEX" not in stripped and "DROP " not in stripped
    assert "GRANT " not in stripped and "REVOKE " not in stripped


def _plan_nodes(plan):
    node = plan[0]["Plan"]
    def walk(value):
        yield value
        for child in value.get("Plans", []):
            yield from walk(child)
    return list(walk(node))


def _claim_selects(monkeypatch, source=SOURCE):
    """Capture actual claim SELECTs, stop at its existing version fence."""
    from modules.oom_sakkie import bounded_postgres_read as bounded
    calls = []
    class Capture:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def cursor(self):
            return self
        def execute(self, query, params=None):
            calls.append((query, params))
            return self
        def fetchone(self):
            query = calls[-1][0]
            if "app_private.rootline_device_registry" in query:
                return (1,)
            if query.startswith("select review_json->'rootline_execution'->>'execution_id'"):
                return ("different-version-stops-before-write",)
            return None
    with monkeypatch.context() as patch:
        patch.setattr(store, "EVENT_SOURCE", source)
        patch.setattr(bounded, "connect_bounded_rootline_postgres", lambda **kwargs: Capture())
        value = store._claim_eskom_command({"device_id": "fixture-grid-001",
            "device_key": "ifttt_smartlife:smartlife_owner_account:fixture-grid-001:1",
            "desired_state": "ON", "decision": {"eskom_fresh": True, "eskom_requested_state": "ON"},
            "previous_readback": {"authoritative": True, "device_id": "fixture-grid-001", "state": "OFF"}})
        assert value["status"] == "eskom_observation_version_changed"
    pending, = [query for query, _ in calls if query.startswith("select 1 from public.sam_live_stock_conversation_review_events c")]
    latest, = [query for query, _ in calls if query.startswith("select review_json->'rootline_execution'->>'execution_id'")]
    assert not any(query.lower().lstrip().startswith(("insert", "update", "delete")) for query, _ in calls)
    return pending, latest


def test_claim_sql_only_adds_production_source_literals_and_custom_fallback(monkeypatch):
    production = _claim_selects(monkeypatch)
    custom = _claim_selects(monkeypatch, "custom_source")
    for actual, original in zip(production, custom):
        stripped = actual
        for alias in ("c.", "t.", ""):
            stripped = stripped.replace(" and " + alias + "event_source='" + SOURCE + "'", "")
        assert stripped == original


def test_actual_full_history_order_payload_parity_and_unforced_plan(db, record_property, monkeypatch):
    with db() as connection:
        # A source-heavy, multi-device stream reproduces the original broad
        # source-index path, without importing any production history or secrets.
        connection.execute("set local statement_timeout='30s'")
        for start in range(1, 246235, 20000):
            connection.execute("""insert into public.sam_live_stock_conversation_review_events(review_event_id,event_source,created_at,review_json)
                select 'noise-'||n,case when n<=39020 then 'rootline_irrigation_execution' else 'other_source' end,
                  %s::timestamptz+n*interval '1 second',
                  jsonb_build_object('rootline_execution',jsonb_build_object('device_key','noise-'||n,
                    'action',case when n%%2=0 then 'record_eskom_completed' else 'record_notification_delivery' end,
                    'opaque',repeat(md5(n::text),16)))
                from generate_series(%s::integer,%s::integer)n""", (NOW, start, min(start + 19999, 246234)))
        rows = [(f"target-{n:04}", NOW + timedelta(seconds=n // 2),
                 {"device_key": "grid-key", "action": ACTIONS[n % 4],
                  "execution_id": "fixture-" + str(n // 4),
                  "opaque": [None, True, 1, "Gri\u00ebd", {"history": "x" * 2000}]})
                for n in range(104)]
        _add(connection, rows)
        # The locked store path intentionally includes unknown, malformed and
        # future action envelopes; the index must not narrow that history.
        _add(connection, [("other-action-" + str(n), NOW + timedelta(seconds=n),
            {"device_key": "grid-key", "action": value, "opaque": [None, False]})
            for n, value in enumerate((None, [], "future_action", 7))])
        connection.execute("analyze public.sam_live_stock_conversation_review_events")
        connection.execute("set local statement_timeout='3s'")
        before = connection.execute(REFERENCE, (SOURCE, "grid-key")).fetchall()
        before_plan = connection.execute("explain(format json) " + REFERENCE, (SOURCE, "grid-key")).fetchone()[0]
        _build_indexes(connection)
        connection.execute("analyze public.sam_live_stock_conversation_review_events")
        for mode in ("auto", "force_generic_plan", "force_custom_plan"):
            connection.execute("set local plan_cache_mode=" + mode)
            connection.execute("prepare eskom_history(text,text) as " + store._ESKOM_HISTORY_SQL.replace("%s", "$1", 1).replace("%s", "$2", 1))
            after = connection.execute("execute eskom_history('rootline_irrigation_execution','grid-key')").fetchall()
            plan = connection.execute("explain(analyze,buffers,format json) execute eskom_history('rootline_irrigation_execution','grid-key')").fetchone()[0]
            assert after == before and len(after) == 104
            assert index.ESKOM_INDEX_NAME in json.dumps(plan)
            access = [node for node in _plan_nodes(plan) if node.get("Index Name") == index.ESKOM_INDEX_NAME]
            assert len(access) == 1 and "device_key" in access[0]["Index Cond"]
            assert all(node["Node Type"] not in {"Seq Scan", "Parallel Seq Scan"} for node in _plan_nodes(plan))
            # Exact broad-scan choice depends on fixture statistics/cost settings;
            # the production observation chose a source bitmap, this fixture may
            # choose a parallel sequential scan. Neither has a device access path.
            assert index.ESKOM_INDEX_NAME not in json.dumps(before_plan)
            assert "Sort" in json.dumps(before_plan)
            connection.execute("prepare eskom_locked(text,text) as " + store._ESKOM_LOCKED_HISTORY_SQL.replace("%s", "$1", 1).replace("%s", "$2", 1))
            locked = connection.execute("execute eskom_locked('rootline_irrigation_execution','grid-key')").fetchall()
            assert locked == connection.execute(LOCKED_REFERENCE, (SOURCE, "grid-key")).fetchall()
            assert len(locked) == 108
            locked_plan = connection.execute("explain(analyze,buffers,format json) execute eskom_locked('rootline_irrigation_execution','grid-key')").fetchone()[0]
            locked_access = [node for node in _plan_nodes(locked_plan) if node.get("Index Name") == index.ESKOM_INDEX_NAME]
            assert len(locked_access) == 1 and "device_key" in locked_access[0]["Index Cond"]
            assert all(node["Node Type"] not in {"Seq Scan", "Parallel Seq Scan"} for node in _plan_nodes(locked_plan))
            record_property("synthetic_plans_" + mode, json.dumps({"mode": mode, "source_rows": 39020,
                "total_background_rows": 246234, "before": before_plan, "filtered": plan, "locked": locked_plan}))
            actual_claim = _claim_selects(monkeypatch)
            original_claim = _claim_selects(monkeypatch, "custom_source")
            for n, (actual, original) in enumerate(zip(actual_claim, original_claim)):
                parameters = (SOURCE, "grid-key", SOURCE) if n == 0 else (SOURCE, "grid-key")
                prepared = actual
                for position in range(len(parameters)):
                    prepared = prepared.replace("%s", "$" + str(position + 1), 1)
                name = "eskom_claim_" + str(n)
                connection.execute("prepare " + name + "(" + ",".join(["text"] * len(parameters)) + ") as " + prepared)
                invocation = "execute " + name + "('rootline_irrigation_execution','grid-key'" + (",'rootline_irrigation_execution'" if n == 0 else "") + ")"
                assert connection.execute(invocation).fetchall() == connection.execute(original, parameters).fetchall()
                claim_plan = connection.execute("explain(analyze,buffers,format json) " + invocation).fetchone()[0]
                # The latest-completion query may choose either exact index and a
                # bounded small sort. Do not force a cost-based choice in fixtures.
                assert any(name in json.dumps(claim_plan) for name in
                    (index.ESKOM_INDEX_NAME, index.ESKOM_COMPLETED_INDEX_NAME))
                if n == 0:
                    assert index.ESKOM_COMPLETED_INDEX_NAME in json.dumps(claim_plan)
                record_property("synthetic_claim_plan_" + mode + "_" + str(n), json.dumps(claim_plan))
                connection.execute("deallocate " + name)
            for key in ("grid-key", "noise-2", "missing"):
                assert connection.execute(store._ESKOM_HISTORY_SQL, (SOURCE, key)).fetchall() == connection.execute(REFERENCE, (SOURCE, key)).fetchall()
            connection.execute("deallocate eskom_history")
            connection.execute("deallocate eskom_locked")


def test_malformed_relevant_and_other_sources_preserve_exact_old_semantics(db, monkeypatch):
    malformed = [None, [], 3, "legacy", {}, {"device_key": "grid-key"},
        {"device_key": "grid-key", "action": None},
        {"device_key": "grid-key", "action": []},
        {"device_key": "grid-key", "action": "record_eskom_completed", "execution_id": None},
        {"device_key": 7, "action": "claim_eskom_before_command"}]
    with db() as connection:
        _add(connection, [("malformed-" + str(n), NOW + timedelta(seconds=n), row) for n, row in enumerate(malformed)])
        _add(connection, [("custom", NOW, {"device_key": "grid-key", "action": ACTIONS[0], "execution_id": "custom"})], source="custom_source")
        _build_indexes(connection)
        for source, key in ((SOURCE, "grid-key"), (SOURCE, "7"), (SOURCE, "missing"), ("custom_source", "grid-key")):
            expected = [row[0] for row in connection.execute(REFERENCE, (source, key)).fetchall()]
            monkeypatch.setattr(store, "EVENT_SOURCE", source)
            assert store._load("load_eskom_events", key, connection=connection) == expected
            expected_locked = [row[0] for row in connection.execute(LOCKED_REFERENCE, (source, key)).fetchall()]
            assert store._eskom_locked_events(connection, {"device_key": key}) == expected_locked


def test_actual_default_factory_setup_cursor_full_fetch_and_whole_cycle_no_replay(db, monkeypatch):
    from tests.test_rootline_eskom_runtime import CONFIG, Store, Switch, canonical, power
    from modules.telemetry.rootline_eskom_runtime import run_eskom_cycle, EskomObservationCache
    key = "ifttt_smartlife:smartlife_owner_account:" + CONFIG["ROOTLINE_ESKOM_DEVICE_ID"] + ":1"
    with db() as connection:
        _add(connection, [("completed-old", NOW - timedelta(days=4),
            {"device_key": key, "action": "record_eskom_completed", "execution_id": "prior"})])
        _build_indexes(connection)
    url = os.environ["ROOTLINE_ESKOM_HISTORY_TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    native_connect = psycopg.connect
    calls, acquisitions, closed = [], [], []
    class TracedCursor(psycopg.Cursor):
        def execute(self, query, params=None, **kwargs):
            calls.append((str(query), params))
            return super().execute(query, params, **kwargs)
    def acquire(value, **kwargs):
        assert value == url
        acquisitions.append(deepcopy(kwargs))
        result = native_connect(value, cursor_factory=TracedCursor, **kwargs)
        closed.append(result)
        return result
    monkeypatch.setattr(psycopg, "connect", acquire)
    writes = Store()
    # Keep real bounded production load; the existing no-network command-store
    # fixture exercises runtime claim/dispatch/readback/completion semantics.
    def bridge(action, body):
        if action == "load_eskom_events":
            history = store.rootline_irrigation_execution_store(action, body)
            assert history == [{"device_key": key, "action": "record_eskom_completed", "execution_id": "prior"}]
            return history + deepcopy(writes.rows)
        if action == "claim_eskom_before_command" and not writes.rows:
            writes.rows.append({"action": "record_eskom_completed", "execution_id": "prior"})
        return writes(action, body)
    switch = Switch()
    def cycle():
        return run_eskom_cycle(power=power(observed_at=NOW.isoformat()), configuration=CONFIG,
            canonical=canonical(), store=bridge, now=NOW, clock=lambda: NOW,
            readback=lambda: {**switch.read(), "retrieved_at": NOW.isoformat()},
            dispatch=switch.send, observation_cache=EskomObservationCache())
    assert cycle()["status"] == "eskom_state_verified"
    assert cycle()["status"] == "eskom_current_state_retained"
    assert [state for state, _ in switch.calls] == ["ON"]
    assert len(acquisitions) == 2 and all(connection.closed for connection in closed)
    assert all(item["connect_timeout"] == 3 for item in acquisitions)
    assert all("statement_timeout=3000" in item["options"] and "lock_timeout=1000" in item["options"] for item in acquisitions)
    assert sum(query == store._ESKOM_HISTORY_SQL for query, _ in calls) == 2
    for query, _ in calls:
        assert not query.lower().lstrip().startswith(("insert", "update", "delete"))
    assert sum(query == "set transaction read only" for query, _ in calls) == 2
    assert sum(query == "set local statement_timeout='3000ms'" for query, _ in calls) == 2
    assert sum(query == "set local lock_timeout='1000ms'" for query, _ in calls) == 2


def test_actual_default_factory_timeout_closes_and_cannot_readback_or_command(db, monkeypatch):
    from tests.test_rootline_eskom_runtime import CONFIG, canonical, power
    from modules.telemetry.rootline_eskom_runtime import run_eskom_cycle
    monkeypatch.setenv("DATABASE_URL", os.environ["ROOTLINE_ESKOM_HISTORY_TEST_DATABASE_URL"])
    native_connect = psycopg.connect
    connections = []
    class TimedCursor(psycopg.Cursor):
        def execute(self, query, params=None, **kwargs):
            # Fault injection at the actual history SQL, under its real 3s cap.
            if query == store._ESKOM_HISTORY_SQL:
                return super().execute("select pg_sleep(4)")
            return super().execute(query, params, **kwargs)
    def acquire(*args, **kwargs):
        connection = native_connect(*args, cursor_factory=TimedCursor, **kwargs)
        connections.append(connection)
        return connection
    monkeypatch.setattr(psycopg, "connect", acquire)
    def forbidden(*a, **k):
        pytest.fail("history failure must stop before provider or write")
    result = run_eskom_cycle(power=power(observed_at=NOW.isoformat()), configuration=CONFIG,
        canonical=canonical(), store=store.rootline_irrigation_execution_store, now=NOW,
        clock=lambda: NOW, readback=forbidden, dispatch=forbidden)
    assert result["status"] == "eskom_evidence_or_persistence_unavailable"
    assert result["failure_stage"] == "history_load"
    assert result["current_failure"]["sqlstate"] == "57014"
    assert result["hardware_commands"] == 0 and result["writes_farm_data"] is False
    assert result["effects_unknown"] is False
    assert len(connections) == 1 and connections[0].closed


def test_whole_actual_transaction_store_soc_edges_and_no_repeat(db, monkeypatch):
    """Real default factory, claim/edge/complete writers; provider is local fake."""
    import uuid
    from tests.test_rootline_eskom_runtime import CONFIG, canonical
    from modules.telemetry.rootline_eskom_runtime import run_eskom_cycle, EskomObservationCache
    device = "synthetic-grid-" + uuid.uuid4().hex
    key = "ifttt_smartlife:smartlife_owner_account:" + device + ":1"
    config = {**CONFIG, "ROOTLINE_ESKOM_DEVICE_ID": device}
    evidence = canonical()
    evidence["device_record"]["device_id"] = device
    with db() as connection:
        connection.execute((Path(__file__).parents[1] / "supabase/migrations/202608170001_add_rootline_device_registry.sql").read_text(encoding="utf-8"))
        connection.execute("insert into app_private.rootline_standing_authorities(standing_authority_id,version,issuer,policy_sha256,active,policy_payload) values(%s,'1','isolated-test',%s,true,'{}')", (device, "a" * 64))
        connection.execute("insert into app_private.rootline_device_registry(device_key,contract_version,device_record,commissioning_stage,standing_authority_id,standing_authority_version,evidence_digest,registry_generation) values(%s,'rootline_device_spine.v1','{}','standing_active',%s,'1',%s,1)", (key, device, "a" * 64))
        _build_indexes(connection)
    monkeypatch.setenv("DATABASE_URL", os.environ["ROOTLINE_ESKOM_HISTORY_TEST_DATABASE_URL"])
    state = "OFF"
    sent = []
    def database_clock():
        with db() as connection:
            return connection.execute("select clock_timestamp()").fetchone()[0]
    def readback():
        # Instrumented Windows fixture proved Python's receipt clock preceded
        # the already-returned DB sender clock (see retained diagnostic). Use
        # the real custody clock for this fake provider; guards stay unchanged.
        observed = database_clock()
        return {"authoritative": True, "device_id": device, "online": True,
                "switch_code": "switch_1", "state": state,
                "retrieved_at": observed.isoformat(), "evidence_id": "fixture-" + state}
    def dispatch(desired, identity):
        nonlocal state
        sent.append((desired, identity))
        state = desired
        return {"accepted_unambiguous": True}
    def cycle(soc):
        now = database_clock()
        return run_eskom_cycle(power={"observed_at": now.isoformat(), "battery_soc_pct": soc},
            configuration=config, canonical=evidence, store=store.rootline_irrigation_execution_store,
            now=now, clock=database_clock,
            readback=readback, dispatch=dispatch, observation_cache=EskomObservationCache())
    assert cycle(30)["status"] == "eskom_state_verified"
    assert cycle(30)["status"] == "eskom_current_state_retained"
    assert cycle(32)["status"] == "eskom_current_state_retained"
    assert cycle(35)["status"] == "eskom_state_verified"
    assert cycle(35)["status"] == "eskom_current_state_retained"
    assert [value for value, _ in sent] == ["ON", "OFF"]
    with db() as connection:
        history = store._load("load_eskom_events", key, connection=connection)
        assert len(history) == 8
        assert [row["action"] for row in history] == list(ACTIONS) * 2
        assert len({row["execution_id"] for row in history}) == 2
        assert all(row.get("outcome", {}).get("accepted_unambiguous") is True
                   for row in history if row["action"] == "record_eskom_command_outcome")


@pytest.mark.parametrize("name", [index.ESKOM_INDEX_NAME, index.ESKOM_COMPLETED_INDEX_NAME])
@pytest.mark.parametrize("position,value", [(0, "r"), (1, "wrong"), (2, False), (3, False), (4, False)])
def test_wrong_existing_index_is_never_rebuilt(name, position, value):
    from tests.test_rootline_restoration_index_migration import IndexConnection
    connection = IndexConnection(index.ESKOM_MIGRATION_ID, existing=True)
    row = list(connection.rows[name])
    row[position] = value
    connection.rows[name] = tuple(row)
    with pytest.raises(RuntimeError, match="definition_or_state_mismatch"):
        index.prepare_index(connection, index.ESKOM_MIGRATION_ID)
    assert not any(query in {item[2] for item in connection.contracts} or "DROP " in query for query, _ in connection.calls)


def test_concurrent_prepare_once_restores_settings_and_failed_build_does_not_retry():
    from tests.test_rootline_restoration_index_migration import IndexConnection
    connection = IndexConnection(index.ESKOM_MIGRATION_ID)
    assert index.prepare_index(connection, index.ESKOM_MIGRATION_ID) == "created_exact_valid"
    assert index.prepare_index(connection, index.ESKOM_MIGRATION_ID) == "existing_exact_valid"
    assert sum(query == connection.create for query, _ in connection.calls) == 1
    assert connection.settings == {"statement_timeout": 300000, "lock_timeout": 60000}
    failed = IndexConnection(index.ESKOM_MIGRATION_ID)
    failed.fail_build = True
    with pytest.raises(RuntimeError, match="synthetic_build_failure"):
        index.prepare_index(failed, index.ESKOM_MIGRATION_ID)
    assert failed.settings == {"statement_timeout": 300000, "lock_timeout": 60000}
    assert sum(query == failed.create for query, _ in failed.calls) == 1


def test_partial_pair_checks_wrong_sibling_before_build_and_retains_failed_second():
    from tests.test_rootline_restoration_index_migration import IndexConnection
    wrong = IndexConnection(index.ESKOM_MIGRATION_ID, existing=True)
    wrong.rows[index.ESKOM_INDEX_NAME] = None
    wrong.rows[index.ESKOM_COMPLETED_INDEX_NAME] = ("i", "wrong", True, True, True)
    with pytest.raises(RuntimeError, match="definition_or_state_mismatch"):
        index.prepare_index(wrong, index.ESKOM_MIGRATION_ID)
    assert not any(query in {item[2] for item in wrong.contracts} for query, _ in wrong.calls)
    partial = IndexConnection(index.ESKOM_MIGRATION_ID)
    partial.fail_name = index.ESKOM_COMPLETED_INDEX_NAME
    with pytest.raises(RuntimeError, match="synthetic_build_failure"):
        index.prepare_index(partial, index.ESKOM_MIGRATION_ID)
    assert partial.rows[index.ESKOM_INDEX_NAME] is not None
    assert partial.rows[index.ESKOM_COMPLETED_INDEX_NAME] is None
    assert partial.settings == {"statement_timeout": 300000, "lock_timeout": 60000}
    assert not any("DROP " in query for query, _ in partial.calls)


@pytest.mark.parametrize("claim_id,completion_id,completion_source,expected", [
    ("legacy", "legacy", SOURCE, []),
    ("7", 7, SOURCE, []),
    ({"legacy": True}, {"legacy": True}, SOURCE, []),
    ("legacy", None, SOURCE, [(1,)]),
    (None, None, SOURCE, [(1,)]),
    ("legacy", "legacy", "other_source", [(1,)]),
])
def test_completion_identity_preserves_legacy_missing_device_and_malformed_values(db, monkeypatch,
        claim_id, completion_id, completion_source, expected):
    with db() as connection:
        _add(connection, [("claim", NOW, {"device_key": "grid-key",
            "action": "claim_eskom_before_command", "execution_id": claim_id})])
        # Deliberately no device_key: the original query allows this historical
        # completion to match, and NULL must remain SQL NULL (never equality).
        _add(connection, [("completion", NOW + timedelta(seconds=1),
            {"action": "record_eskom_completed", "execution_id": completion_id})], source=completion_source)
        original = _claim_selects(monkeypatch, "custom_source")[0]
        actual = _claim_selects(monkeypatch)[0]
        parameters = (SOURCE, "grid-key", SOURCE)
        assert connection.execute(original, parameters).fetchall() == expected
        _build_indexes(connection)
        for mode in ("force_generic_plan", "force_custom_plan"):
            connection.execute("set local plan_cache_mode=" + mode)
            connection.execute("prepare legacy_completion(text,text,text) as " + actual.replace("%s", "$1", 1).replace("%s", "$2", 1).replace("%s", "$3", 1))
            assert connection.execute("execute legacy_completion('rootline_irrigation_execution','grid-key','rootline_irrigation_execution')").fetchall() == expected
            connection.execute("deallocate legacy_completion")


@pytest.mark.parametrize("autocommit,status", [(False, TransactionStatus.IDLE), (True, TransactionStatus.INTRANS)])
def test_concurrent_preparer_never_commits_callers_transaction(autocommit, status):
    from tests.test_rootline_restoration_index_migration import IndexConnection
    connection = IndexConnection(index.ESKOM_MIGRATION_ID)
    connection.autocommit = autocommit
    connection.info.transaction_status = status
    with pytest.raises(RuntimeError, match="requires_idle_autocommit"):
        index.prepare_index(connection, index.ESKOM_MIGRATION_ID)
    assert connection.calls == []


def test_real_concurrent_preparation_exact_definition_and_verify_only_replay_rollback(db):
    with db() as connection:
        _add(connection, [("history", NOW, {"device_key": "grid-key", "action": ACTIONS[0], "execution_id": "claim"})])
    with db() as connection:
        before = connection.execute("select to_jsonb(e) from public.sam_live_stock_conversation_review_events e order by review_event_id").fetchall()
        before_acl = connection.execute("select relowner,relacl,relrowsecurity,relforcerowsecurity from pg_class where oid='public.sam_live_stock_conversation_review_events'::regclass").fetchone()
        connection.commit()
        connection.autocommit = True
        assert index.prepare_index(connection, index.ESKOM_MIGRATION_ID) == "created_exact_valid"
        assert index.prepare_index(connection, index.ESKOM_MIGRATION_ID) == "existing_exact_valid"
    with db() as connection:
        class Rollback(Exception):
            pass
        with pytest.raises(Rollback):
            with connection.transaction():
                connection.execute(SQL_PATH.read_text(encoding="utf-8"))
                raise Rollback()
        assert connection.execute("select count(*) from app_private.migration_log").fetchone()[0] == 0
        assert index.verify_index(connection, migration_id=index.ESKOM_MIGRATION_ID)
        connection.execute(SQL_PATH.read_text(encoding="utf-8"))
        connection.execute(SQL_PATH.read_text(encoding="utf-8"))
        assert connection.execute("select migration_id,description from app_private.migration_log").fetchall() == [(index.ESKOM_MIGRATION_ID, index.ESKOM_DESCRIPTION)]
        assert connection.execute("select to_jsonb(e) from public.sam_live_stock_conversation_review_events e order by review_event_id").fetchall() == before
        assert connection.execute("select relowner,relacl,relrowsecurity,relforcerowsecurity from pg_class where oid='public.sam_live_stock_conversation_review_events'::regclass").fetchone() == before_acl
        with pytest.raises(psycopg.errors.RaiseException, match="migration_log_mismatch"):
            with connection.transaction():
                connection.execute("update app_private.migration_log set description='conflict'")
                connection.execute(SQL_PATH.read_text(encoding="utf-8"))
