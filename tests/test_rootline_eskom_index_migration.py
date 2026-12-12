"""One additive Eskom index after the fully verified 21-entry production rail."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
from unittest.mock import patch

import pytest
from scripts import run_render_production_migrations as rail
from scripts import rootline_accounting_index as index
from tests import test_charlie_admin_ledger_migration_rail as ledger_tests
from tests import test_charlie_mission_access_migration_rail as security
from tests import test_rootline_accounting_index_migration as accounting
from tests.test_rootline_restoration_index_migration import IndexConnection

# Reuse the real historical fixtures without importing their test functions.
for name, obj in vars(ledger_tests).items():
    if hasattr(obj, '_fixture_function_marker') or hasattr(obj, '_pytestfixturefunction'):
        globals()[name] = obj

ALL = rail.ALLOWLIST[:next(i + 1 for i, item in enumerate(rail.ALLOWLIST)
                              if item.migration_id == index.ESKOM_MIGRATION_ID)]
ITEM = ALL[-1]
PREFIX = ALL[:-1]


@pytest.fixture(autouse=True)
def closed_eskom_profile(request):
    # This historical ROOT22 contract must not absorb a later Gmail tail.
    if request.module.__name__ == __name__:
        with patch.object(rail, 'ALLOWLIST', ALL):
            yield
    else:
        yield


def test_exact_append_keeps_the_complete_21_item_prefix():
    assert len(ALL) == 22 and PREFIX == ledger_tests.ALL
    assert ITEM.migration_id == index.ESKOM_MIGRATION_ID
    assert hashlib.sha256(rail._load_sql(ITEM).encode()).hexdigest() == ITEM.sha256
    assert ITEM.migration_id not in (*rail.BASELINE_ELIGIBLE_IDS, *rail.LEGACY_ADOPTION_RECEIPT_IDS)
    assert rail._rootline_catalog_scope(ALL) == rail._rootline_catalog_scope(PREFIX)


@pytest.fixture
def applied21(applied20):
    with patch.object(rail, 'ALLOWLIST', PREFIX):
        rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    return snapshot()


def snapshot():
    state = security.state()
    with accounting.connect() as db:
        state['rootline_history'] = accounting.state(db)[3]
        state['ledger_rows'] = db.execute('select to_jsonb(r),xmin::text from public.charlie_admin_work_items r order by work_item_id').fetchall()
        state['catalog'] = rail._catalog_snapshot(db)
    return state


def test_real_append_full_history_custody_and_no_write_replay(applied21):
    result = rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert result['eskom_device_history_index_preparation'] == 'created_exact_valid'
    assert result['migrations'][-1]['outcome'] == 'applied'
    after = snapshot()
    for name in ('history', 'rootline_history', 'ledger_rows', 'baselines', 'access'):
        assert after[name] == applied21[name]
    for name in ('receipts', 'anchors', 'checkpoints', 'logs'):
        assert len(after[name]) == len(applied21[name]) + 1
        assert all(row in after[name] for row in applied21[name])
    with accounting.connect() as db:
        assert rail._prior_catalog_without_prepared_restoration(db, after['catalog'][0], migration_id=ITEM.migration_id) == applied21['catalog'][0]
    replay = rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert replay['migrations'][-1]['receipt_id'] == result['migrations'][-1]['receipt_id']
    assert replay['migrations'][-1]['outcome'] == 'already_applied'
    assert snapshot() == after


def test_receipt_failure_rolls_back_and_keeps_only_valid_prepared_index(applied21):
    original = rail._verify_migration_readback
    def fail(connection, item):
        if item == ITEM:
            raise RuntimeError('synthetic_after_eskom_verification_sql')
        return original(connection, item)
    with patch.object(rail, '_verify_migration_readback', fail):
        with pytest.raises(RuntimeError, match='migration_transaction_failed_and_rolled_back:.*eskom_device_history_index_may_persist'):
            rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    after = snapshot()
    for name in set(after) - {'catalog'}:
        assert after[name] == applied21[name]
    with accounting.connect() as db:
        assert index.verify_index(db, migration_id=ITEM.migration_id)
        assert rail._prior_catalog_without_prepared_restoration(db, after['catalog'][0], migration_id=ITEM.migration_id) == applied21['catalog'][0]
    result = rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert result['eskom_device_history_index_preparation'] == 'existing_exact_valid'


def test_cannot_batch_missing_ledger21_into_eskom22(applied20):
    before = security.state()
    with pytest.raises(RuntimeError, match='rootline_accounting_index_predecessor_not_applied:.*charlie_admin'):
        rail.run(security.legacy.DATABASE_URL, security.legacy.ENV)
    assert security.state() == before
    with accounting.connect() as db:
        assert not index.verify_index(db, required=False, migration_id=ITEM.migration_id)


def test_real_concurrent_runs_share_one_receipt(applied21):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: rail.run(security.legacy.DATABASE_URL, security.legacy.ENV), range(2)))
    assert {result['migrations'][-1]['outcome'] for result in results} == {'applied', 'already_applied'}
    assert len({result['migrations'][-1]['receipt_id'] for result in results}) == 1
    assert len(snapshot()['receipts']) == len(applied21['receipts']) + 1


@pytest.mark.parametrize('contract_number', [0, 1])
@pytest.mark.parametrize('attack', ['definition', 'duplicate', 'invalid', 'unique', 'not_live'])
def test_only_exact_valid_prepared_addition_can_be_subtracted(attack, contract_number):
    connection = IndexConnection(ITEM.migration_id, existing=True)
    name, definition, _, _ = connection.contracts[contract_number]
    row = ['public', 'sam_live_stock_conversation_review_events', name,
           False, False, True, True, definition]
    if attack == 'definition': row[-1] = 'wrong'
    if attack == 'invalid': row[5] = False
    if attack == 'unique': row[3] = True
    if attack == 'not_live': connection.rows[name] = (*connection.rows[name][:4], False)
    manifest = {'indexes': [row, row] if attack == 'duplicate' else [row]}
    before = deepcopy(manifest)
    with pytest.raises(RuntimeError):
        rail._prior_catalog_without_prepared_restoration(connection, manifest, migration_id=ITEM.migration_id)
    assert manifest == before
