"""Exact future Gmail25 schema, effective ACL, parent preservation and full trigger custody."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import charlie_email_contract as email
from scripts import run_render_production_migrations as rail
from tests.test_charlie_email_postgres import URL, schema, setup

pytestmark = pytest.mark.skipif(not URL, reason="explicit disposable CHARLIE_EMAIL_TEST_DATABASE_URL required")

FUTURE25 = rail.ALLOWLIST + (rail.AllowedMigration(email.MIGRATION_ID,email.FILENAME,email.SQL_SHA256),)

@pytest.fixture(autouse=True)
def future_email25_profile():
    # Source-stage24 stays dormant; only this owned fixture appends futureGmail25.
    with patch.object(rail,"ALLOWLIST",FUTURE25):yield


@pytest.fixture
def fresh(setup):
    import psycopg
    with psycopg.connect(URL) as db:
        assert db.info.dbname == "charlie_phase_two_test" and db.info.host in {"localhost", "127.0.0.1"}
        db.execute("drop table public.charlie_email_sources,app_private.charlie_gmail_oauth_states,app_private.charlie_gmail_connections")
        db.execute("delete from app_private.migration_log where migration_id=%s", (email.MIGRATION_ID,))
        for table in email.PRIVATE_RAILS:
            db.execute(psycopg.sql.SQL("alter table {} disable row level security").format(psycopg.sql.Identifier(*table.split("."))))
            db.execute(psycopg.sql.SQL("grant all on table {} to anon,authenticated,service_role").format(psycopg.sql.Identifier(*table.split("."))))
        try:
            yield db
        finally:
            db.rollback()


def test_frozen_prior24_prefix_sql_and_three_new_relations_plus_private_custody():
    assert len(rail.ALLOWLIST) == 25
    assert rail.ALLOWLIST[-1].migration_id == email.MIGRATION_ID
    assert rail.ALLOWLIST[-2].migration_id == rail.accounting_index.NOTIFICATION_CANDIDATE_MIGRATION_ID
    assert rail.ALLOWLIST[-3].migration_id == rail.accounting_index.DELIVERED_MIGRATION_ID
    assert rail._json_sha256(rail._allowlist_payload(rail.ALLOWLIST[:-2])) == '6fd217bdf9d66db2eaa8a47b4c26a3b6ec65a9f41f9c7e5a029c3565cbb81fac'
    assert email.PRIOR_PREFIX_SHA256 == "c7dcc6f6c4db581a9eb54baac0a80e64288d1a58d2a958d25bbf764d2c384285"
    assert rail._json_sha256(rail._allowlist_payload(rail.ALLOWLIST[:-1])) == email.PRIOR_PREFIX_SHA256
    assert sha256((rail.REPO_ROOT / "supabase/migrations" / email.FILENAME).read_bytes()).hexdigest() == email.SQL_SHA256
    assert rail._rootline_catalog_scope(rail.ALLOWLIST)[0] == rail._rootline_catalog_scope(rail.ALLOWLIST[:-1])[0] + list(email.RELATIONS)
    assert email.MIGRATION_ID not in (*rail.BASELINE_ELIGIBLE_IDS, *rail.LEGACY_ADOPTION_RECEIPT_IDS)


def test_exact_first_apply_keeps_every_parent_row_and_non_delta_catalogue(fresh):
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    proof = email.verify(fresh, rail._catalog_snapshot, before=before)
    assert proof["parent_history_preserved_this_attempt"] is True
    assert proof["public_client_access"] is False
    assert len(email.expected_structure()["foreign_keys"]) == 4
    assert len(email.expected_structure()["internal_triggers"]) == 16


@pytest.mark.parametrize("builtin_owner", ["postgres", "supabase_admin"])
@pytest.mark.parametrize("field,value", [(0,"other_schema"),(1,"other_table"),(2,"not_generated"),(3,"D"),
    (4,999),(5,"changed definition"),(6,"other_schema"),(7,"other_constraint"),(8,"p"),(9,True),(10,True),
    (11,False),(12,"other_schema"),(13,"other_table"),(14,"other_schema"),(15,"other_parent"),
    (16,"public"),(17,"different_function"),(18,"unexpected arguments"),(19,"other_function_owner")])
def test_all_stable_trigger_fields_and_only_legitimate_identifiers(field,value,builtin_owner):
    from scripts.charlie_admin_ledger_contract import FK_FUNCTIONS
    contract = {name: {"arguments": "", "owner": builtin_owner} for name in FK_FUNCTIONS}
    expected = email.expected_structure(contract)
    # Reconstruct a physically shaped generated name/definition; the pure reader
    # must normalize only its legitimate OID, preserving every semantic field.
    raw = deepcopy(expected)
    for number,row in enumerate(raw["internal_triggers"]):
        kind = "c" if row[:2] == row[12:14] else "a"
        row[2] = f"RI_ConstraintTrigger_{kind}_{700000+number}"
        row[5] = row[5].replace('"<generated>"', '"'+row[2]+'"', 1)
    assert email.normalized_structure(raw) == expected
    raw["internal_triggers"][0][field] = value
    try:
        normalized = email.normalized_structure(raw)
    except RuntimeError:
        return
    assert normalized != expected


def test_builtin_expected_owner_is_bound_without_mutating_the_pinned_fixture():
    from scripts.charlie_admin_ledger_contract import FK_FUNCTIONS
    contract = {name: {"arguments": "", "owner": "supabase_admin"} for name in FK_FUNCTIONS}
    original = email.expected_structure()
    expected = email.expected_structure(contract)
    assert {row[19] for row in original["internal_triggers"]} == {"postgres"}
    assert {row[19] for row in expected["internal_triggers"]} == {"supabase_admin"}
    for observed, fixture in zip(expected["internal_triggers"], original["internal_triggers"], strict=True):
        assert observed[:19] == fixture[:19]
    assert email.expected_structure() == original


def _set_builtin_owner(db):
    from psycopg import sql
    from scripts.charlie_admin_ledger_contract import FK_FUNCTIONS
    db.execute("create role gmail23_builtin_owner nologin")
    for name in FK_FUNCTIONS:
        db.execute(sql.SQL("alter function pg_catalog.{}() owner to gmail23_builtin_owner").format(sql.Identifier(name)))


def test_actual_nonfixture_builtin_owner_first_apply_and_readback(fresh):
    _set_builtin_owner(fresh)
    before = email.prepare(fresh, rail._catalog_snapshot)
    assert {item["owner"] for item in before["builtins"].values()} == {"gmail23_builtin_owner"}
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    assert email.verify(fresh, rail._catalog_snapshot, before=before)["parent_history_preserved_this_attempt"] is True
    assert email.verify(fresh, rail._catalog_snapshot)["migration_log_present"] is True
    # fresh rolls back the function/role changes together with the fixture.


def test_builtin_owner_change_during_apply_is_not_accepted(fresh):
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    _set_builtin_owner(fresh)
    with pytest.raises(RuntimeError, match="parent_history_or_builtins_changed"):
        email.verify(fresh, rail._catalog_snapshot, before=before)


@pytest.mark.parametrize("sql", [
    "grant maintain on public.charlie_email_sources to anon",
    "grant select(refresh_ciphertext) on app_private.charlie_gmail_connections to anon",
    "alter table public.charlie_email_sources disable row level security",
    "alter table app_private.charlie_gmail_connections add column unexpected text",
    "create policy synthetic_exposure on public.charlie_email_sources using (true)",
    "alter table public.charlie_email_sources disable trigger all",
])
def test_actual_effective_acl_schema_or_trigger_drift_is_rejected(fresh, sql):
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    fresh.execute(sql)
    with pytest.raises(RuntimeError):
        email.verify(fresh, rail._catalog_snapshot, before=before)


def test_changed_owner_history_and_default_acl_cannot_hide_behind_correct_schema(fresh):
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    fresh.execute("update public.charlie_owner_bindings set last_seen_at=now()+interval '1 second'")
    with pytest.raises(RuntimeError, match="parent_history"):
        email.verify(fresh, rail._catalog_snapshot, before=before)


def test_replay_checkpoint_contains_full_grantor_role_and_default_custody(setup):
    import psycopg
    with psycopg.connect(URL) as db:
        original = rail._catalog_snapshot(db, relations=list(email.RELATIONS), functions=[])[0]
        assert original["charlie_email_security_custody_v1"]["version"] == 1
        db.execute("alter default privileges in schema app_private grant select on tables to service_role")
        after = rail._catalog_snapshot(db, relations=list(email.RELATIONS), functions=[])[0]
        assert after != original
        db.rollback()


@pytest.mark.parametrize("table", email.PRIVATE_RAILS)
def test_existing_private_rail_rls_and_residual_access_must_close(fresh, table):
    import psycopg
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    assert email.verify(fresh, rail._catalog_snapshot, before=before)["public_client_access"] is False
    fresh.execute(psycopg.sql.SQL("grant maintain on table {} to authenticated").format(psycopg.sql.Identifier(*table.split("."))))
    with pytest.raises(RuntimeError, match="effective_access"):
        email.verify(fresh, rail._catalog_snapshot, before=before)


def test_pg17_table_revoke_also_removes_matching_direct_column_grants(fresh):
    fresh.execute("grant select(content) on public.charlie_conversation_messages to anon")
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    assert email.verify(fresh, rail._catalog_snapshot, before=before)["public_client_access"] is False


def test_nonpublic_acl_and_all_existing_private_history_retained(fresh):
    fresh.execute("grant select on public.charlie_notification_outbox to service_role")
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    email.verify(fresh, rail._catalog_snapshot, before=before)
    fresh.execute("revoke select on public.charlie_notification_outbox from service_role")
    with pytest.raises(RuntimeError, match="nonpublic_or_column_acl"):
        email.verify(fresh, rail._catalog_snapshot, before=before)



def test_residual_inherited_column_access_rejects_whole_transaction(fresh):
    fresh.execute("create role gmail23_inherited_reader nologin")
    fresh.execute("grant gmail23_inherited_reader to anon")
    fresh.execute("grant select(content) on public.charlie_conversation_messages to gmail23_inherited_reader")
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    with pytest.raises(RuntimeError, match="effective_access"):
        email.verify(fresh, rail._catalog_snapshot, before=before)


@pytest.mark.parametrize("table", email.PRIVATE_RAILS)
def test_each_existing_private_rail_requires_rls_even_without_public_grants(fresh, table):
    import psycopg
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    fresh.execute(psycopg.sql.SQL("alter table {} disable row level security").format(psycopg.sql.Identifier(*table.split("."))))
    with pytest.raises(RuntimeError, match="private_rails_rls_required"):
        email.verify(fresh, rail._catalog_snapshot, before=before)


def test_role_membership_change_does_not_hide_behind_zero_public_acl(fresh):
    before = email.prepare(fresh, rail._catalog_snapshot)
    fresh.execute(rail._load_sql(rail.ALLOWLIST[-1]))
    fresh.execute("alter role service_role bypassrls")
    with pytest.raises(RuntimeError, match="role_or_default_acl_changed"):
        email.verify(fresh, rail._catalog_snapshot, before=before)
