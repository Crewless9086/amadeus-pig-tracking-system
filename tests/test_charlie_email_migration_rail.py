"""Actual complete21â†’22 closed runner ceremony, never a production target."""

from unittest.mock import patch

import pytest

from scripts import charlie_email_contract as email
from scripts import run_render_production_migrations as rail
from tests import test_charlie_mission_access_migration_rail as security

for name, obj in vars(security).items():
    if hasattr(obj, "_fixture_function_marker") or hasattr(obj, "_pytestfixturefunction"):
        globals()[name] = obj

ALL = rail.ALLOWLIST


@pytest.fixture(autouse=True)
def clear_email_fixture():
    if not security.legacy.DATABASE_URL:
        pytest.skip("explicit disposable render_migration_rail_test required")
    def cleanup():
        with security.db() as db:
            db.execute("drop table if exists public.charlie_email_sources,app_private.charlie_gmail_oauth_states,app_private.charlie_gmail_connections")
            db.execute("drop table if exists public.charlie_admin_work_items")
    cleanup()
    try:
        yield
    finally:
        cleanup()


@pytest.fixture
def applied21(prefix):
    with patch.object(rail, "ALLOWLIST", ALL[:20]):
        rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    with security.db() as db:
        private = (rail.REPO_ROOT / "supabase/migrations/202607170002_create_charlie_private_executive_interface.sql").read_text(encoding="utf-8")
        db.execute(private.split("insert into public.charlie_delegation_policies")[0])
        executive = (rail.REPO_ROOT / "supabase/migrations/202607170001_create_charlie_executive_control_plane.sql").read_text(encoding="utf-8")
        outbox = executive.split("create table if not exists public.charlie_notification_outbox", 1)[1].split(";", 1)[0]
        db.execute("create table if not exists public.charlie_notification_outbox" + outbox)
    with patch.object(rail, "ALLOWLIST", ALL[:21]):
        rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    return security.state()


def test_complete_closed_runner_append_replay_and_all_prior_custody(applied21):
    first = rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert first["migrations"][-1]["outcome"] == "applied"
    after = security.state()
    for key in ("receipts", "anchors", "checkpoints", "logs"):
        assert all(row in after[key] for row in applied21[key])
        assert len(after[key]) == len(applied21[key]) + 1
    assert after["history"] == applied21["history"] and after["baselines"] == applied21["baselines"]
    replay = rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert replay["migrations"][-1]["outcome"] == "already_applied"
    assert replay["migrations"][-1]["receipt_id"] == first["migrations"][-1]["receipt_id"]
    assert security.state() == after


def test_cannot_batch_missing21_and22(prefix):
    before = security.state()
    with pytest.raises(RuntimeError, match="charlie_email_requires_exact_receipted_ledger_prefix"):
        rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert security.state() == before


def test_failure_after22_sql_rolls_back_all_three_tables_log_and_parent_changes(applied21):
    original = rail._verify_migration_readback
    def failure(db, item, **kwargs):
        if item.migration_id == email.MIGRATION_ID:
            raise RuntimeError("synthetic_gmail22_postcondition_failure")
        return original(db, item, **kwargs)
    with patch.object(rail, "_verify_migration_readback", failure):
        with pytest.raises(RuntimeError, match="migration_transaction_failed_and_rolled_back"):
            rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    after = security.state()
    assert after["history"] == applied21["history"]
    assert after["anchors"] == applied21["anchors"] and after["checkpoints"] == applied21["checkpoints"]
    assert after["logs"] == applied21["logs"] and after["baselines"] == applied21["baselines"]
    with security.db() as db:
        for relation in email.NEW_RELATIONS:
            assert db.execute("select to_regclass(%s)", (relation,)).fetchone()[0] is None
        failed = db.execute("select migration_id,outcome from app_private.production_migration_receipts where outcome='failed'").fetchall()
        assert failed == []  # the existing closed runner records no success/failure receipt after rollback
    assert after == applied21
