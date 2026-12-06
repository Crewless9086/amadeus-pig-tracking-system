"""PR1500 through the complete existing ROOTLINE prefix; disposable PostgreSQL17."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import re
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest

from scripts import run_render_production_migrations as rail
from scripts import charlie_mission_access as access
from tests import test_render_production_migration_rail as legacy
from tests.test_rootline_zone_containment_index_migration import (
    ready_zone_containment, ready_auxiliary, ready_camp, ready_restoration,
    accounting_ready, predecessor, purpose_predecessor,
)

ALL = rail.ALLOWLIST[:next(i + 1 for i, item in enumerate(rail.ALLOWLIST) if item.migration_id == access.MIGRATION_ID)]
ROOTLINE_PREFIX = ALL[:-1]
ITEM = ALL[-1]


@pytest.fixture(autouse=True)
def closed_security_profile(request):
    """Retain the exact historical security20 ceremony when later tails exist."""
    if request.module.__name__ == __name__:
        with patch.object(rail, "ALLOWLIST", ALL):
            yield
    else:
        yield


def db():
    from urllib.parse import urlparse
    target = urlparse(legacy.DATABASE_URL)
    assert target.hostname in {"127.0.0.1", "localhost"} and target.path == "/render_migration_rail_test"
    connection = psycopg.connect(legacy.DATABASE_URL)
    assert connection.info.server_version >= 170000
    return connection


def seed():
    with db() as connection:
        connection.execute("drop table if exists public.charlie_mission_events")
        connection.execute("drop table if exists public.charlie_missions")
        for role in ("service_role", "charlie_admission_reader", "synthetic_access_reader"):
            if not connection.execute("select 1 from pg_roles where rolname=%s", (role,)).fetchone():
                connection.execute(psycopg.sql.SQL("create role {} nologin").format(psycopg.sql.Identifier(role)))
        connection.execute("alter role synthetic_access_reader inherit")
        connection.execute("alter role service_role inherit")
        connection.execute("revoke synthetic_access_reader from anon, authenticated,service_role,charlie_admission_reader")
        connection.execute("revoke pg_read_all_data from anon, authenticated")
        connection.execute((rail.REPO_ROOT / "supabase/migrations/202606300001_create_charlie_mission_queue.sql").read_text())
        connection.execute("grant usage on schema public to service_role,charlie_admission_reader")
        connection.execute("grant all privileges on public.charlie_missions,public.charlie_mission_events to public,anon,authenticated,service_role")
        connection.execute("grant select on public.charlie_missions,public.charlie_mission_events to charlie_admission_reader")
        connection.execute("grant select(status),update(status) on public.charlie_missions to anon,authenticated")
        connection.execute("insert into public.charlie_missions(mission_id,status,raw_text,title,urgency,mission_type,approval_level,metadata_json) values('SYNTHETIC-CHARLIE','paused','synthetic local request','Synthetic held mission','normal','planning','LEVEL0','{\"admitted\":false}'::jsonb)")
        connection.execute("insert into public.charlie_mission_events(event_id,mission_id,event_type,metadata_json) select 'SYNTHETIC-EVENT-'||n,'SYNTHETIC-CHARLIE','synthetic',jsonb_build_object('n',n) from generate_series(1,405) n")


@pytest.fixture
def isolated_rootline_prefix(request):
    # Imported historical fixtures call catalogue readers outside their own
    # run() patches. Construct that history with its actual pre-security scope,
    # even on a fresh database where CHARLIE relations do not yet exist.
    with patch.object(rail, "ALLOWLIST", ROOTLINE_PREFIX):
        return request.getfixturevalue("ready_zone_containment")


@pytest.fixture
def prefix(isolated_rootline_prefix):
    for end in (18,19):
        with patch.object(rail, "ALLOWLIST", ROOTLINE_PREFIX[:end]):
            rail.run(legacy.DATABASE_URL, legacy.ENV)
    seed()
    return state()


def state():
    with db() as connection:
        return {
            "history": access._history(connection),
            "access": access._access(connection),
            "receipts": connection.execute("select to_jsonb(r) from app_private.production_migration_receipts r order by migration_id").fetchall(),
            "anchors": connection.execute("select to_jsonb(r) from app_private.production_migration_receipt_identity_anchors r order by receipt_id").fetchall(),
            "baselines": connection.execute("select to_jsonb(r) from app_private.production_migration_baselines r order by baseline_id").fetchall(),
            "checkpoints": connection.execute("select to_jsonb(r) from app_private.production_migration_catalog_checkpoints r order by created_at,checkpoint_id").fetchall(),
            "logs": connection.execute("select to_jsonb(r) from app_private.migration_log r order by migration_id").fetchall(),
        }


def test_exact_append_preserves_all_eighteen_rootline_entries_and_sql_bytes():
    assert len(ROOTLINE_PREFIX) == 19
    assert ROOTLINE_PREFIX[-1].migration_id == rail.accounting_index.REASSESSMENT_MIGRATION_ID
    assert ITEM.migration_id == access.MIGRATION_ID
    assert hashlib.sha256(rail._load_sql(ITEM).encode()).hexdigest() == access.SHA256
    assert access.SHA256 == "94f4d4b4559005462a636e8d724d0e965fa84bb6cba2dd3ce1bad7e121a51b21"
    assert ITEM.migration_id not in (*rail.BASELINE_ELIGIBLE_IDS, *rail.LEGACY_ADOPTION_RECEIPT_IDS)
    old = rail._rootline_catalog_scope(ROOTLINE_PREFIX)
    current = rail._rootline_catalog_scope(ALL)
    assert current == (old[0] + list(access.RELATIONS), old[1])
    unrelated = rail.AllowedMigration("20990101_other", "other.sql", "0"*64)
    assert rail._rootline_catalog_scope(ROOTLINE_PREFIX + (unrelated,)) == old


def test_complete_eighteen_to_nineteen_application_and_replay_preserve_history(prefix):
    first = rail.run(legacy.DATABASE_URL, legacy.ENV)
    assert first["migrations"][-1]["outcome"] == "applied"
    assert first["migrations"][-1]["readback"]["history_preserved_this_attempt"]
    after = state()
    assert after["history"] == prefix["history"]
    assert after["baselines"] == prefix["baselines"]
    for key in ("receipts", "anchors", "checkpoints", "logs"):
        assert all(row in after[key] for row in prefix[key])
        assert len(after[key]) == len(prefix[key]) + 1
    assert not any(row[4] for row in after["access"]["effective"] if row[0] in access.PUBLIC_CLIENTS)
    assert any(row[3] == "MAINTAIN" and row[4] for row in prefix["access"]["effective"] if row[0] == "anon")
    second = rail.run(legacy.DATABASE_URL, legacy.ENV)
    assert second["migrations"][-1]["outcome"] == "already_applied"
    assert second["migrations"][-1]["receipt_id"] == first["migrations"][-1]["receipt_id"]
    assert state() == after


def test_real_concurrent_runs_produce_one_security_receipt(prefix):
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: rail.run(legacy.DATABASE_URL, legacy.ENV), range(2)))
    assert {result["migrations"][-1]["outcome"] for result in results} == {"applied", "already_applied"}
    assert results[0]["migrations"][-1]["receipt_id"] == results[1]["migrations"][-1]["receipt_id"]
    assert state()["history"] == prefix["history"]


@pytest.mark.parametrize("mutation,error", [
    ("insert into public.charlie_mission_events(event_id,mission_id,event_type,metadata_json) values('SYNTHETIC-UNEXPECTED','SYNTHETIC-CHARLIE','changed','{}')", "history_changed"),
    ("update public.charlie_missions set status='approved'", "history_changed"),
    ("delete from public.charlie_mission_events where event_id='SYNTHETIC-EVENT-1'", "history_changed"),
    ("revoke delete on public.charlie_missions from service_role", "backend_required_access_missing"),
    ("revoke select on public.charlie_missions from charlie_admission_reader", "backend_required_access_missing"),
    ("grant update on public.charlie_missions to synthetic_access_reader", "other_acl_changed"),
    ("alter table public.charlie_missions add column unexpected text", "history_changed|unrelated_catalog_changed"),
    ("grant pg_read_all_data to anon", "effective_public_privilege_remains"),
])
def test_postimage_corruption_rolls_back_acl_rows_receipts_and_checkpoints(prefix, mutation, error):
    original = rail._verify_migration_readback
    def corrupt(connection, item, **kwargs):
        if item == ITEM:
            connection.execute(mutation)
        return original(connection, item, **kwargs)
    with patch.object(rail, "_verify_migration_readback", side_effect=corrupt):
        with pytest.raises(RuntimeError, match="migration_transaction_failed_and_rolled_back") as failure:
            rail.run(legacy.DATABASE_URL, legacy.ENV)
        assert re.search(error, str(failure.value.__cause__))
    assert state() == prefix


@pytest.mark.parametrize("privilege", ["MAINTAIN", "SELECT", "UPDATE"])
def test_effective_inherited_public_access_refuses_and_rolls_back(prefix, privilege):
    with db() as connection:
        connection.execute(f"grant {privilege} on public.charlie_missions to synthetic_access_reader")
        connection.execute("grant synthetic_access_reader to anon")
    before = state()
    with pytest.raises(RuntimeError, match="migration_transaction_failed_and_rolled_back") as failure:
        rail.run(legacy.DATABASE_URL, legacy.ENV)
    assert "public_client_table_privilege_remains" in str(failure.value.__cause__)
    assert state() == before


def test_inherited_column_only_access_is_not_hidden_by_table_revocation(prefix):
    with db() as connection:
        connection.execute("grant select(status) on public.charlie_missions to synthetic_access_reader")
        connection.execute("grant synthetic_access_reader to authenticated")
    before = state()
    with pytest.raises(RuntimeError, match="migration_transaction_failed_and_rolled_back") as failure:
        rail.run(legacy.DATABASE_URL, legacy.ENV)
    assert "public_client_column_privilege_remains" in str(failure.value.__cause__)
    assert state() == before


@pytest.mark.parametrize("attack", [
    "grant maintain on public.charlie_missions to anon",
    "grant select(status) on public.charlie_missions to authenticated",
    "alter table public.charlie_missions enable row level security",
])
def test_replay_catalogue_drift_refuses_without_rewriting_old_receipts(prefix, attack):
    rail.run(legacy.DATABASE_URL, legacy.ENV)
    with db() as connection:
        connection.execute(attack)
    before = state()
    with pytest.raises(RuntimeError, match="catalog_drift"):
        rail.run(legacy.DATABASE_URL, legacy.ENV)
    assert state() == before


def test_stricter_transaction_limits_and_row_lock_contention_are_preserved(prefix):
    with db() as connection:
        connection.execute("set local lock_timeout='90ms'")
        connection.execute("set local statement_timeout='2000ms'")
        access._bound_and_lock(connection)
        assert connection.execute("show lock_timeout").fetchone()[0] == "90ms"
        assert connection.execute("show statement_timeout").fetchone()[0] == "2s"
    with db() as blocker:
        blocker.execute("update public.charlie_missions set status=status")
        with db() as contender:
            contender.execute("set local lock_timeout='90ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                access._bound_and_lock(contender)
    assert state() == prefix


def test_security_tail_requires_latest_rootline_index_receipt_before_any_index_effect(isolated_rootline_prefix):
    seed()
    with patch.object(rail.accounting_index, "prepare_index") as prepare:
        with pytest.raises(RuntimeError, match="charlie_access_requires_exact_receipted_index_prefix"):
            rail.run(legacy.DATABASE_URL, legacy.ENV)
        prepare.assert_not_called()


@pytest.mark.parametrize("mutation", [
    "grant synthetic_access_reader to service_role",
    "alter role service_role noinherit",
])
def test_replay_binds_scoped_role_and_membership_security_custody(prefix, mutation):
    rail.run(legacy.DATABASE_URL, legacy.ENV)
    with db() as connection:
        connection.execute(mutation)
    before = state()
    with pytest.raises(RuntimeError, match="catalog_drift"):
        rail.run(legacy.DATABASE_URL, legacy.ENV)
    assert state() == before


def test_replay_binds_grantor_even_with_identical_effective_access_and_old_catalogue(prefix):
    with db() as connection:
        connection.execute("grant all privileges on public.charlie_missions to synthetic_access_reader with grant option")
    rail.run(legacy.DATABASE_URL, legacy.ENV)
    with db() as connection:
        catalog_before = rail._catalog_snapshot(connection)[0]
        assert "charlie_security_custody_v1" in catalog_before
        connection.execute("revoke all privileges on public.charlie_missions from service_role")
        connection.execute("set local role synthetic_access_reader")
        connection.execute("grant all privileges on public.charlie_missions to service_role")
        connection.execute("reset role")
        catalog_after = rail._catalog_snapshot(connection)[0]
    assert catalog_before.pop("charlie_security_custody_v1") != catalog_after.pop("charlie_security_custody_v1")
    assert catalog_before == catalog_after
    before = state()
    with pytest.raises(RuntimeError, match="catalog_drift"):
        rail.run(legacy.DATABASE_URL, legacy.ENV)
    assert state() == before
