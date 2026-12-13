"""Root24 exact additive candidate index after fully receipted Root23; local owned PG only."""
from copy import deepcopy
from unittest.mock import patch
import hashlib
import pytest
from scripts import run_render_production_migrations as rail
from scripts import rootline_accounting_index as index
from tests import test_rootline_delivered_index_migration as delivered
from tests import test_charlie_mission_access_migration_rail as security
from tests import test_rootline_accounting_index_migration as accounting
from tests.test_rootline_restoration_index_migration import IndexConnection

for name,obj in vars(delivered).items():
    if hasattr(obj,'_fixture_function_marker') or hasattr(obj,'_pytestfixturefunction'):
        globals()[name]=obj
# Retain the historical ROOT24 ceremony when later production tails exist.
ALL=rail.ALLOWLIST[:next(i for i,x in enumerate(rail.ALLOWLIST,1)
                       if x.migration_id==index.NOTIFICATION_CANDIDATE_MIGRATION_ID)]
ITEM=ALL[-1]
PREFIX=ALL[:-1]

@pytest.fixture(autouse=True)
def closed_notification_candidate_profile(request):
    if request.module.__name__==__name__:
        with patch.object(rail,'ALLOWLIST',ALL):yield
    else:yield

snapshot=delivered.snapshot

@pytest.fixture
def applied23(applied22):
    with patch.object(rail,'ALLOWLIST',PREFIX):
        rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    return snapshot()

def test_exact_append_preserves_all23_and_dormant_gmail():
    assert len(ALL)==24 and PREFIX==delivered.ALL
    assert ITEM.migration_id==index.NOTIFICATION_CANDIDATE_MIGRATION_ID
    assert rail._json_sha256(rail._allowlist_payload(PREFIX))=='6fd217bdf9d66db2eaa8a47b4c26a3b6ec65a9f41f9c7e5a029c3565cbb81fac'
    assert hashlib.sha256(rail._load_sql(ITEM).encode()).hexdigest()==ITEM.sha256
    assert rail.charlie_email.MIGRATION_ID not in {x.migration_id for x in ALL}
    assert rail.charlie_email.PRIOR_PREFIX_SHA256==rail._json_sha256(rail._allowlist_payload(ALL))
    assert rail._rootline_catalog_scope(ALL)==rail._rootline_catalog_scope(PREFIX)
    assert index.NOTIFICATION_CANDIDATE_EXPECTED_DEFINITION.replace("'","''") in rail._load_sql(ITEM)
    assert ITEM.migration_id not in (*rail.BASELINE_ELIGIBLE_IDS,*rail.LEGACY_ADOPTION_RECEIPT_IDS)

def test_real23_to24_preserves_full_history_catalogue_and_zero_write_replay(applied23):
    result=rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert result['notification_candidate_index_preparation']=='created_exact_valid'
    assert result['migrations'][-1]['outcome']=='applied'
    assert result['migrations'][-1]['receipt_identity']['ordinal']==24
    after=snapshot()
    for name in ('history','rootline_history','ledger_rows','baselines','access','role_custody','memberships','defaults'):
        assert after[name]==applied23[name]
    for name in ('receipts','anchors','checkpoints','logs'):
        assert len(after[name])==len(applied23[name])+1
        assert all(row in after[name] for row in applied23[name])
    for name,rows in applied23['physical_custody'].items():
        assert all(row in after['physical_custody'][name] for row in rows)
    with accounting.connect() as db:
        assert index.verify_index(db,migration_id=ITEM.migration_id)
        assert rail._prior_catalog_without_prepared_restoration(db,after['catalog'][0],migration_id=ITEM.migration_id)==applied23['catalog'][0]
    again=rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert again['notification_candidate_index_preparation']=='existing_exact_valid'
    assert again['migrations'][-1]['outcome']=='already_applied'
    assert again['migrations'][-1]['receipt_id']==result['migrations'][-1]['receipt_id']
    assert snapshot()==after

def test_missing23_refuses_before_any_prepare_or_history_write(applied22):
    before=snapshot()
    with pytest.raises(RuntimeError,match='rootline_notification_candidate_requires_exact_receipted_23_prefix'):
        rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert snapshot()==before
    with accounting.connect() as db:
        assert not index.verify_index(db,required=False,migration_id=ITEM.migration_id)

def test_transaction_failure_preserves_only_exact_concurrent_index(applied23):
    original=rail._verify_migration_readback
    def fail(db,item,**kwargs):
        if item==ITEM:raise RuntimeError('synthetic_notification_candidate_post_sql_failure')
        return original(db,item,**kwargs)
    with patch.object(rail,'_verify_migration_readback',fail):
        with pytest.raises(RuntimeError,match='migration_transaction_failed_and_rolled_back:.*notification_candidate_index_may_persist'):
            rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    after=snapshot()
    for name in set(after)-{'catalog'}:assert after[name]==applied23[name]
    with accounting.connect() as db:
        assert index.verify_index(db,migration_id=ITEM.migration_id)
        assert rail._prior_catalog_without_prepared_restoration(db,after['catalog'][0],migration_id=ITEM.migration_id)==applied23['catalog'][0]
    result=rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert result['notification_candidate_index_preparation']=='existing_exact_valid'
    assert result['migrations'][-1]['outcome']=='applied'

def test_wrong_existing_index_preserved_and_rejected(applied23):
    with accounting.connect() as db:
        db.execute('create index '+index.NOTIFICATION_CANDIDATE_INDEX_NAME+" on public.sam_live_stock_conversation_review_events(created_at) where event_source='rootline_irrigation_execution'")
    before=snapshot()
    with pytest.raises(RuntimeError,match='rootline_notification_candidate_index_catalog_mismatch'):
        rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert snapshot()==before

def test_catalogue_subtraction_only_exact_valid_additive_index():
    contract=index._contracts(index.NOTIFICATION_CANDIDATE_MIGRATION_ID)[0]
    name,definition,_create,_error=contract
    good=['public','sam_live_stock_conversation_review_events',name,False,False,True,True,definition]
    db=IndexConnection(ITEM.migration_id,existing=True)
    assert rail._prior_catalog_without_prepared_restoration(db,{'indexes':[good]},migration_id=ITEM.migration_id)=={'indexes':[]}
    # Unrelated identities remain in the full catalogue; never subtract them.
    for field in range(3):
        unrelated=deepcopy(good);unrelated[field]=str(unrelated[field])+'-changed'
        manifest={'indexes':[unrelated]}
        assert rail._prior_catalog_without_prepared_restoration(db,manifest,migration_id=ITEM.migration_id)==manifest
    for field in range(3,len(good)):
        bad=deepcopy(good)
        bad[field]=not bad[field] if type(bad[field]) is bool else str(bad[field])+'-changed'
        with pytest.raises(RuntimeError,match='catalog_mismatch'):
            rail._prior_catalog_without_prepared_restoration(db,{'indexes':[bad]},migration_id=ITEM.migration_id)

@pytest.mark.parametrize('attack', ['source_key','created_key','order','action','valid','ready','live'])
def test_contract_rejects_wrong_keys_predicate_order_and_state(attack):
    db=IndexConnection(ITEM.migration_id,existing=True)
    row=list(db.row)
    if attack=='source_key':row[1]=row[1].replace('(event_source, created_at, review_event_id)','(created_at, review_event_id)')
    elif attack=='created_key':row[1]=row[1].replace('created_at, review_event_id','review_event_id, created_at')
    elif attack=='order':row[1]=row[1].replace('created_at, review_event_id','created_at DESC, review_event_id DESC')
    elif attack=='action':row[1]=row[1].replace('mark_active','mark_stopping')
    elif attack=='valid':row[2]=False
    elif attack=='ready':row[3]=False
    elif attack=='live':row[4]=False
    db.row=tuple(row)
    with pytest.raises(RuntimeError,match='definition_or_state_mismatch'):
        index.verify_index(db,migration_id=ITEM.migration_id)
    assert not any('CREATE INDEX' in call[0] for call in db.calls)
