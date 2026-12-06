"""Actual PostgreSQL programme/revision ownership; no providers or live database.

The reporting evidence loader is supplied complete synthetic facts; the saved
programme lookup, locks, CAS, append, readback, commit and rollback are real.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from modules.oom_sakkie import bounded_postgres_read as bounded
from modules.telemetry import rootline_specialist_result as specialist
from modules.telemetry import rootline_water_energy_plan as plan
from modules.telemetry.rootline_cycle_budget import cycle_budget
from tests.test_rootline_water_energy_plan import daily_program_facts

NOW = datetime(2026, 12, 6, 14, 26, 34, tzinfo=timezone.utc)
URL = os.getenv("ROOTLINE_REPORTING_SESSION_TEST_URL", "")


@pytest.fixture(scope="module")
def database():
    if not URL:
        pytest.skip("explicit disposable reporting PostgreSQL required")
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    target = conninfo_to_dict(URL)
    assert target.get("host") == "127.0.0.1"
    assert target.get("dbname") == "rootline_reporting_session115"
    assert set(target) <= {"host", "port", "user", "dbname", "password"}
    assert not any(os.getenv(k) for k in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"))
    expected_directory = os.getenv("ROOTLINE_REPORTING_SESSION_TEST_DATA_DIRECTORY")
    with psycopg.connect(URL) as db:
        assert db.execute("select current_database()").fetchone()[0] == "rootline_reporting_session115"
        if expected_directory:
            assert Path(db.execute("select current_setting('data_directory')").fetchone()[0]).resolve() == Path(expected_directory).resolve()
        migrations = Path(__file__).resolve().parents[1] / "supabase/migrations"
        names = ("202605210001_foundation_migration_log.sql",
            "202605210005_create_telemetry_power_tables.sql",
            "202605220001_create_telemetry_weather_tables.sql",
            "202605230001_create_irrigation_tables.sql",
            "202605230003_create_telemetry_rollup_tables.sql",
            "202607280001_create_rootline_water_energy_plans.sql",
            "202608030001_extend_rootline_fraction_observations.sql")
        for name in names:
            if name == names[0] or not db.execute(
                    "select 1 from app_private.migration_log where migration_id=%s", (name[:-4],)).fetchone():
                ddl = (migrations / name).read_text(encoding="utf8")
                # This test proves canonical SQL, not deployed Supabase grants.
                ddl = re.sub(r"(?ims)^\s*(?:grant|revoke)\b[^;]+;", "", ddl)
                db.execute(ddl)
    return psycopg


@pytest.fixture
def scenario(database, monkeypatch):
    real_connect = database.connect
    with real_connect(URL) as db:
        db.execute("truncate public.rootline_water_energy_plan_generations, public.rootline_water_energy_plan_identities cascade")
    facts = daily_program_facts(NOW)
    metrics = {"connections": [], "sql": [], "lookup_error_once": False}

    class CountingCursor(database.Cursor):
        def execute(self, query, params=None, **kwargs):
            text = str(query)
            metrics["sql"].append(text)
            if metrics["lookup_error_once"] and "then g.plan_json-'recent_irrigation_history'" in text:
                metrics["lookup_error_once"] = False
                return super().execute("select 1/0", **kwargs)
            return super().execute(query, params, **kwargs)

    class CountingConnection(database.Connection):
        def rollback(self):
            self.test_rolled_back = True
            return super().rollback()

        def __exit__(self, kind, value, traceback):
            self.test_exit_kind = None if kind is None else kind.__name__
            return super().__exit__(kind, value, traceback)

    def connect(*args, **kwargs):
        assert args and args[0] == URL, "fixture may connect only to its exact synthetic target"
        kwargs["cursor_factory"] = CountingCursor
        db = CountingConnection.connect(*args, **kwargs)
        metrics["connections"].append(db)
        return db

    monkeypatch.setattr(database, "connect", connect)
    monkeypatch.setattr(specialist, "read_current_water_energy_evidence",
        lambda **kw: (deepcopy(facts), NOW.date().isoformat(), NOW))
    original_enrichment = specialist._with_provider_availability
    enriched = []

    def enrich(result, **kwargs):
        assert all(db.closed for db in metrics["connections"])
        enriched.append(True)
        return original_enrichment(result, **{**kwargs, "_read_results": {
            "presentation_provider_availability": {"status": "synthetic-no-provider"},
            "presentation_input_health": {"status": "synthetic-no-provider"}}})

    monkeypatch.setattr(specialist, "_with_provider_availability", enrich)

    def reset():
        assert all(db.closed for db in metrics["connections"])
        metrics["connections"].clear()
        metrics["sql"].clear()
        enriched.clear()

    def seed(at=NOW):
        saved = plan.build_daily_program(deepcopy(facts), NOW.date().isoformat(), now=at)
        value, status = plan.append_water_energy_plan(saved, "reporting-session-fixture", URL)
        assert status < 400 and value["success"] is True
        return value

    def count():
        with real_connect(URL) as db:
            return db.execute("select count(*) from public.rootline_water_energy_plan_generations").fetchone()[0]

    def refresh():
        import time
        with cycle_budget(time.monotonic() + 25):
            return specialist.refresh_current_rootline_specialist_result(
                database_url=URL, now=NOW, evidence_cutoff=NOW)

    return SimpleNamespace(facts=facts, metrics=metrics, seed=seed, reset=reset,
        count=count, refresh=refresh, real_connect=real_connect, enriched=enriched)


def test_full_refresh_existing_programme_matches_original_projection_and_reduces_connections(scenario, monkeypatch, record_property):
    s = scenario
    s.seed()
    s.reset()
    session = specialist._reporting_program_session
    with monkeypatch.context() as old:
        # The unchanged missing/legacy branch is the original ensure+revision rail.
        old.setattr(specialist, "_reporting_program_session", lambda *a, **kw: nullcontext(None))
        before = s.refresh()
    assert before["success"] is True
    old_connections, old_sql = len(s.metrics["connections"]), list(s.metrics["sql"])
    assert old_connections == 2
    with s.real_connect(URL) as db:
        db.execute("truncate public.rootline_water_energy_plan_generations, public.rootline_water_energy_plan_identities cascade")
    s.seed()
    s.reset()
    after = s.refresh()
    assert after == before
    assert specialist._reporting_program_session is session
    assert len(s.metrics["connections"]) == 1
    assert len(s.metrics["sql"]) < len(old_sql)
    assert any("then g.plan_json-'recent_irrigation_history'" in q for q in s.metrics["sql"])
    assert any("select g.generation" in q for q in s.metrics["sql"])
    assert s.count() == 2
    record_property("original_connections", old_connections)
    record_property("shared_connections", len(s.metrics["connections"]))
    record_property("original_explicit_sql_calls", len(old_sql))
    record_property("shared_explicit_sql_calls", len(s.metrics["sql"]))
    record_property("shared_sql", json.dumps(s.metrics["sql"]))
    record_property("production_latency_claim", False)


def test_replay_same_generation_and_no_new_writes(scenario):
    s = scenario
    s.seed()
    first = s.refresh()
    count = s.count()
    s.reset()
    second = s.refresh()
    assert first == second
    assert s.count() == count
    assert len(s.metrics["connections"]) == 1
    assert not any("rootline_append_water_energy_plan(" in q for q in s.metrics["sql"])
    assert all(db.closed for db in s.metrics["connections"])


def test_caught_revision_error_after_real_append_rolls_back(scenario, monkeypatch):
    s = scenario
    s.seed()
    original = plan._append_program_readback

    def failed(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("synthetic failure after canonical append")

    monkeypatch.setattr(plan, "_append_program_readback", failed)
    s.reset()
    result = s.refresh()
    assert result["success"] is False
    assert result["reason"] == "daily_program_revision_unavailable"
    assert s.count() == 1
    assert s.metrics["connections"][0].test_exit_kind == "_ReportingRevisionFailure"
    assert s.enriched == [True]


def test_missing_programme_creation_commit_survives_later_revision_failure(scenario, monkeypatch):
    s = scenario
    from modules.telemetry import weather_service
    monkeypatch.setattr(weather_service, "get_weather_forecast", lambda *a, **kw: ({"success": True}, 200))
    monkeypatch.setattr(plan, "read_current_water_energy_evidence",
        lambda **kw: (deepcopy(s.facts), NOW.date().isoformat(), NOW))
    original = plan._append_program_readback
    calls = []

    def second_fails(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result)
        if len(calls) == 2:
            raise RuntimeError("synthetic later revision failure")
        return result

    monkeypatch.setattr(plan, "_append_program_readback", second_fails)
    result = s.refresh()
    assert result["success"] is False and len(calls) == 2
    assert s.count() == 1  # Initial programme creation remains independently committed.
    assert len(s.metrics["connections"]) == 4
    assert s.metrics["connections"][0].closed
    assert s.metrics["connections"][-1].test_exit_kind == "RuntimeError"
    assert all(db.closed for db in s.metrics["connections"])
    assert any("pg_advisory_xact_lock" in q for q in s.metrics["sql"])


def test_failed_lookup_transaction_closed_before_original_fallback(scenario, monkeypatch):
    s = scenario
    s.seed()
    s.reset()
    s.metrics["lookup_error_once"] = True
    original = plan.ensure_saved_daily_program

    def fallback(*args, **kwargs):
        assert len(s.metrics["connections"]) == 1
        assert s.metrics["connections"][0].closed
        assert s.metrics["connections"][0].test_rolled_back is True
        return original(*args, **kwargs)

    monkeypatch.setattr(plan, "ensure_saved_daily_program", fallback)
    result = s.refresh()
    assert result["success"] is True
    assert len(s.metrics["connections"]) == 3
    assert all(db.closed for db in s.metrics["connections"])


def test_saved_cutoff_rejection_closes_before_return_without_revision(scenario):
    s = scenario
    s.seed(at=NOW + timedelta(seconds=1))
    s.reset()
    result = s.refresh()
    assert result["success"] is False
    assert result["status"] == "scheduled_reassessment_evidence_after_cutoff"
    assert s.count() == 1
    assert len(s.metrics["connections"]) == 1 and s.metrics["connections"][0].closed
    assert not any("select g.generation" in q or "rootline_append_water_energy_plan(" in q for q in s.metrics["sql"])
    assert s.enriched == []


def test_concurrent_revision_is_read_fresh_under_same_connection(scenario, monkeypatch):
    s = scenario
    s.seed()
    s.reset()
    original = plan.revise_program_remainder
    winners = []

    def race(saved, facts, **kwargs):
        assert kwargs.get("connection") is not None
        changed = deepcopy(facts)
        changed["weather"]["rain_rate_mm_h"] = 8
        def publish():
            latest, status = plan.get_current_water_energy_plan(NOW.date(), URL)
            assert status == 200
            return original(latest, changed, now=NOW, database_url=URL,
                actor_identity="concurrent-reporting-fixture")
        with ThreadPoolExecutor(max_workers=1) as pool:
            winner, code = pool.submit(publish).result(timeout=5)
        assert code < 400 and winner["generation"] == 2
        winners.append(winner)
        return original(saved, facts, **kwargs)

    monkeypatch.setattr(plan, "revise_program_remainder", race)
    result = s.refresh()
    assert result["success"] is True
    assert result["canonical_plan"]["generation"] == winners[0]["generation"]
    assert result["canonical_plan"]["evidence_sha256"] == winners[0]["evidence_sha256"]
    assert s.count() == 2  # Stale candidate did not append a third generation.
    assert all(db.closed for db in s.metrics["connections"])


def test_cancel_after_append_rolls_back_and_never_enriches(scenario, monkeypatch):
    s = scenario
    s.seed()
    original = plan._append_program_readback
    class Cancelled(BaseException):
        pass
    def cancelled(*args, **kwargs):
        original(*args, **kwargs)
        raise Cancelled()
    monkeypatch.setattr(plan, "_append_program_readback", cancelled)
    s.reset()
    with pytest.raises(Cancelled):
        s.refresh()
    assert s.count() == 1 and s.enriched == []
    assert all(db.closed for db in s.metrics["connections"])


def test_future_evidence_rejected_before_any_programme_connection(scenario):
    s = scenario
    s.facts["power"]["observed_at"] = (NOW + timedelta(seconds=1)).isoformat()
    result = s.refresh()
    assert result["success"] is False
    assert result["status"] == "scheduled_reassessment_evidence_after_cutoff"
    assert s.metrics["connections"] == [] and s.count() == 0


def test_unchanged_revision_connection_count_is_not_claimed_as_a_saving(scenario, monkeypatch, record_property):
    s = scenario
    s.seed()
    assert s.refresh()["success"] is True
    s.reset()
    with monkeypatch.context() as old:
        old.setattr(specialist, "_reporting_program_session", lambda *a, **kw: nullcontext(None))
        before = s.refresh()
    old_connections, old_sql = len(s.metrics["connections"]), len(s.metrics["sql"])
    s.reset()
    after = s.refresh()
    assert after == before
    assert old_connections == len(s.metrics["connections"]) == 1
    record_property("unchanged_original_connections", old_connections)
    record_property("unchanged_shared_connections", len(s.metrics["connections"]))
    record_property("unchanged_original_explicit_sql_calls", old_sql)
    record_property("unchanged_shared_explicit_sql_calls", len(s.metrics["sql"]))


def test_deadline_after_append_rolls_back_with_original_failure(scenario, monkeypatch):
    import time
    s = scenario
    s.seed()
    original = plan._append_program_readback
    def expires(*args, **kwargs):
        result = original(*args, **kwargs)
        connection = args[3]
        with cycle_budget(time.monotonic() - 1):
            with connection.cursor() as cursor:
                cursor.execute("select 1")
        return result
    monkeypatch.setattr(plan, "_append_program_readback", expires)
    s.reset()
    result = s.refresh()
    assert result["success"] is False
    assert result["failure_diagnostics"]["error_type"] == "RootlineCycleDeadlineExceeded"
    assert s.count() == 1
    assert s.metrics["connections"][0].test_rolled_back is True
    assert s.enriched == [True]
