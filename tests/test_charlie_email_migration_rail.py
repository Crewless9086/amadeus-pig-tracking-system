"""Explicit FUTURE complete23-to-24 closed runner ceremony, never a production target."""

from unittest.mock import patch

import pytest

from scripts import charlie_email_contract as email
from scripts import run_render_production_migrations as rail
from scripts import rootline_accounting_index as accounting
from tests import test_rootline_accounting_index_migration as accounting_tests
from tests import test_charlie_mission_access_migration_rail as security

for name, obj in vars(security).items():
    if hasattr(obj, "_fixture_function_marker") or hasattr(obj, "_pytestfixturefunction"):
        globals()[name] = obj

ALL = rail.ALLOWLIST + (rail.AllowedMigration(email.MIGRATION_ID,email.FILENAME,email.SQL_SHA256),)

@pytest.fixture(autouse=True)
def future_email24_profile():
    # Test-only future successor, never product allowlist activation.
    with patch.object(rail,"ALLOWLIST",ALL):yield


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
    return snapshot()


@pytest.fixture
def applied22(applied21):
    with patch.object(rail, "ALLOWLIST", ALL[:22]):
        rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    with security.db() as db:
        assert accounting.verify_index(db, migration_id=accounting.ESKOM_MIGRATION_ID)
    return snapshot()


@pytest.fixture
def applied23(applied22):
    with patch.object(rail,"ALLOWLIST",ALL[:23]):
        rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    return snapshot()


def snapshot():
    state = security.state()
    with security.db() as db:
        state["rootline_history"] = accounting_tests.state(db)[3]
    return state


def test_complete_closed_runner_append_replay_and_all_prior_custody(applied23):
    first = rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert first["migrations"][-1]["outcome"] == "applied"
    assert first["migrations"][-1]["readback"]["parent_history_preserved_this_attempt"] is True
    after = snapshot()
    for key in ("receipts", "anchors", "checkpoints", "logs"):
        assert all(row in after[key] for row in applied23[key])
        assert len(after[key]) == len(applied23[key]) + 1
    for key in ("history", "rootline_history", "baselines"):
        assert after[key] == applied23[key]
    with security.db() as db:
        assert accounting.verify_index(db, migration_id=accounting.ESKOM_MIGRATION_ID)
    replay = rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert replay["migrations"][-1]["outcome"] == "already_applied"
    assert replay["migrations"][-1]["receipt_id"] == first["migrations"][-1]["receipt_id"]
    assert snapshot() == after


def test_cannot_batch_missing_rootline23_into_gmail24(applied22):
    before = snapshot()
    with pytest.raises(RuntimeError, match="charlie_email_requires_exact_receipted_rootline23_prefix"):
        rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert snapshot() == before
    with security.db() as db:
        assert not accounting.verify_index(db, required=False, migration_id=accounting.DELIVERED_MIGRATION_ID)
        for relation in email.NEW_RELATIONS:
            assert db.execute("select to_regclass(%s)", (relation,)).fetchone()[0] is None


def test_failure_after24_sql_rolls_back_all_three_tables_log_and_parent_changes(applied23):
    original = rail._verify_migration_readback
    def failure(db, item, **kwargs):
        if item.migration_id == email.MIGRATION_ID:
            raise RuntimeError("synthetic_gmail23_postcondition_failure")
        return original(db, item, **kwargs)
    with patch.object(rail, "_verify_migration_readback", failure):
        with pytest.raises(RuntimeError, match="migration_transaction_failed_and_rolled_back"):
            rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    after = snapshot()
    assert after["history"] == applied23["history"]
    assert after["anchors"] == applied23["anchors"] and after["checkpoints"] == applied23["checkpoints"]
    assert after["logs"] == applied23["logs"] and after["baselines"] == applied23["baselines"]
    with security.db() as db:
        for relation in email.NEW_RELATIONS:
            assert db.execute("select to_regclass(%s)", (relation,)).fetchone()[0] is None
        failed = db.execute("select migration_id,outcome from app_private.production_migration_receipts where outcome='failed'").fetchall()
        assert failed == []  # the existing closed runner records no success/failure receipt after rollback
    assert after == applied23


def test_changed_rootline23_prefix_rejects_before_gmail_changes(applied23):
    before = snapshot()
    with patch.object(email, "PRIOR_PREFIX_SHA256", "0" * 64):
        with pytest.raises(RuntimeError, match="charlie_email_requires_exact_receipted_rootline23_prefix"):
            rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert snapshot() == before


def test_rootline22_index_drift_cannot_be_repaired_or_hidden_by_gmail(applied23):
    # Deliberate local drift is contained by the ordinary prefix22 catalogue gate.
    with security.db() as db:
        db.execute("drop index public.idx_rootline_eskom_completed_execution")
    before = snapshot()
    with pytest.raises(RuntimeError):
        rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert snapshot() == before
    with security.db() as db:
        for relation in email.NEW_RELATIONS:
            assert db.execute("select to_regclass(%s)", (relation,)).fetchone()[0] is None
        assert not accounting.verify_index(db, required=False, migration_id=accounting.ESKOM_MIGRATION_ID)


def test_replay_full_checkpoint_rejects_builtin_owner_drift(applied23):
    from tests.test_charlie_email_migration_contract import _set_builtin_owner
    rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    unchanged = snapshot()
    with security.db() as db:
        try:
            _set_builtin_owner(db)
            # A current builtin remains structurally valid, but the full stored
            # catalogue must still reject a change since the accepted apply.
            assert email.verify(db, rail._catalog_snapshot)["migration_log_present"] is True
            with pytest.raises(RuntimeError, match="migration_catalog_drift"):
                rail._verify_catalog_checkpoint(db, service_id=security.legacy.ENV["RENDER_SERVICE_ID"])
        finally:
            db.rollback()
    assert snapshot() == unchanged
