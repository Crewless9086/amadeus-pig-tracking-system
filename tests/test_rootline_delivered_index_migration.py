"""One additive delivered-report index after the exact receipted ROOT22 prefix."""
from copy import deepcopy
from unittest.mock import patch
import hashlib
import pytest
from scripts import run_render_production_migrations as rail
from scripts import rootline_accounting_index as index
from tests import test_rootline_eskom_index_migration as eskom
from tests import test_charlie_mission_access_migration_rail as security
from tests import test_rootline_accounting_index_migration as accounting
from tests.test_rootline_restoration_index_migration import IndexConnection

for name,obj in vars(eskom).items():
    if hasattr(obj,'_fixture_function_marker') or hasattr(obj,'_pytestfixturefunction'):
        globals()[name]=obj
# Retain the historical ROOT23 ceremony when later production tails exist.
ALL=rail.ALLOWLIST[:next(i+1 for i,item in enumerate(rail.ALLOWLIST)
                       if item.migration_id==index.DELIVERED_MIGRATION_ID)]
ITEM=ALL[-1]
PREFIX=ALL[:-1]

@pytest.fixture(autouse=True)
def closed_delivered_profile(request):
    if request.module.__name__==__name__:
        with patch.object(rail,'ALLOWLIST',ALL):yield
    else:yield

def snapshot():
    state=eskom.snapshot()
    with accounting.connect() as db:
        state['role_custody']=db.execute('select rolname,rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,rolreplication,rolbypassrls,rolconfig from pg_roles order by rolname').fetchall()
        state['memberships']=db.execute('select roleid,member,grantor,admin_option,inherit_option,set_option from pg_auth_members order by roleid,member,grantor').fetchall()
        state['defaults']=db.execute('select to_jsonb(d) from pg_default_acl d order by oid').fetchall()
        state['physical_custody']={table:db.execute('select to_jsonb(r),xmin::text from '+table+' r order by to_jsonb(r)::text').fetchall() for table in (
            'app_private.production_migration_receipts','app_private.production_migration_receipt_identity_anchors',
            'app_private.production_migration_baselines','app_private.production_migration_catalog_checkpoints','app_private.migration_log')}
    return state

@pytest.fixture
def applied22(applied21):
    with patch.object(rail,'ALLOWLIST',PREFIX):
        rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    return snapshot()

def test_exact_append_and_all22_canonical_bytes():
    assert len(ALL)==23 and PREFIX==eskom.ALL and ITEM.migration_id==index.DELIVERED_MIGRATION_ID
    assert rail._json_sha256(rail._allowlist_payload(PREFIX))=='16519128613097a8c696c5f4c0d82a49254bfd7ff1085ad9370dddc887738be9'
    assert hashlib.sha256(rail._load_sql(ITEM).encode()).hexdigest()==ITEM.sha256
    assert rail.charlie_email.MIGRATION_ID not in {x.migration_id for x in ALL}
    assert rail._rootline_catalog_scope(ALL)==rail._rootline_catalog_scope(PREFIX)
    assert index.DELIVERED_EXPECTED_DEFINITION.replace("'","''") in rail._load_sql(ITEM)
    assert ITEM.migration_id not in (*rail.BASELINE_ELIGIBLE_IDS,*rail.LEGACY_ADOPTION_RECEIPT_IDS)

def test_real22_to23_preserves_complete_history_catalogue_roles_and_zero_write_replay(applied22):
    result=rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert result['delivered_report_index_preparation']=='created_exact_valid'
    assert result['migrations'][-1]['outcome']=='applied' and result['migrations'][-1]['receipt_identity']['ordinal']==23
    after=snapshot()
    for name in ('history','rootline_history','ledger_rows','baselines','access','role_custody','memberships','defaults'):
        assert after[name]==applied22[name]
    for name in ('receipts','anchors','checkpoints','logs'):
        assert len(after[name])==len(applied22[name])+1 and all(row in after[name] for row in applied22[name])
    for name,rows in applied22['physical_custody'].items():assert all(row in after['physical_custody'][name] for row in rows)
    with accounting.connect() as db:
        assert index.verify_index(db,migration_id=ITEM.migration_id)
        assert rail._prior_catalog_without_prepared_restoration(db,after['catalog'][0],migration_id=ITEM.migration_id)==applied22['catalog'][0]
    again=rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert again['delivered_report_index_preparation']=='existing_exact_valid'
    assert again['migrations'][-1]['outcome']=='already_applied' and again['migrations'][-1]['receipt_id']==result['migrations'][-1]['receipt_id']
    assert snapshot()==after

def test_missing22_rejected_before_any_prepare_or_history_write(applied21):
    before=snapshot()
    with pytest.raises(RuntimeError,match='rootline_delivered_requires_exact_receipted_22_prefix'):
        rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert snapshot()==before
    with accounting.connect() as db:assert not index.verify_index(db,required=False,migration_id=ITEM.migration_id)

def test_sql_receipt_failure_rolls_back_but_exact_prepared_index_is_preserved(applied22):
    original=rail._verify_migration_readback
    def fail(db,item,**kwargs):
        if item==ITEM:raise RuntimeError('synthetic_delivered_post_sql_failure')
        return original(db,item,**kwargs)
    with patch.object(rail,'_verify_migration_readback',fail):
        with pytest.raises(RuntimeError,match='migration_transaction_failed_and_rolled_back:.*delivered_report_index_may_persist'):
            rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    after=snapshot()
    for name in set(after)-{'catalog'}:assert after[name]==applied22[name]
    with accounting.connect() as db:
        assert index.verify_index(db,migration_id=ITEM.migration_id)
        assert rail._prior_catalog_without_prepared_restoration(db,after['catalog'][0],migration_id=ITEM.migration_id)==applied22['catalog'][0]
    result=rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert result['delivered_report_index_preparation']=='existing_exact_valid' and result['migrations'][-1]['outcome']=='applied'

def test_wrong_existing_index_preserved_and_rejected_before_effect(applied22):
    with accounting.connect() as db:
        db.execute('create index '+index.DELIVERED_INDEX_NAME+" on public.sam_live_stock_conversation_review_events(created_at) where event_source='oom_sakkie_rootline_reassessment'")
    before=snapshot()
    with pytest.raises(RuntimeError,match='rootline_reassessment_delivered_index_catalog_mismatch'):
        rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
    assert snapshot()==before

@pytest.mark.parametrize('attack',['definition','duplicate','invalid','unique','not_live'])
def test_subtraction_only_accepts_exact_valid_additive_index(attack):
    connection=IndexConnection(ITEM.migration_id,existing=True)
    name,definition,_,_=connection.contracts[0]
    row=['public','sam_live_stock_conversation_review_events',name,False,False,True,True,definition]
    if attack=='definition':row[-1]='changed'
    if attack=='invalid':row[5]=False
    if attack=='unique':row[3]=True
    if attack=='not_live':connection.rows[name]=(*connection.rows[name][:4],False)
    manifest={'indexes':[row,row] if attack=='duplicate' else [row]};before=deepcopy(manifest)
    with pytest.raises(RuntimeError):rail._prior_catalog_without_prepared_restoration(connection,manifest,migration_id=ITEM.migration_id)
    assert manifest==before

def test_missing21_in_receipted22_gap_rejected_before_prepare_or_any_extra_history(applied22):
    # Deliberately malformed LOCAL fixture: a later22 receipt must never permit
    # batching a missing21. Transaction-local replica mode removes only the
    # synthetic21 custody rows while retaining the valid catalogue/22 receipt;
    # normal trigger/session semantics are restored when this transaction ends.
    with security.db() as db:
        db.execute("set local session_replication_role='replica'")
        db.execute("delete from app_private.production_migration_receipt_identity_anchors where receipt_id in (select receipt_id from app_private.production_migration_receipts where migration_id=%s)", (rail.charlie_ledger.MIGRATION_ID,))
        db.execute("delete from app_private.production_migration_receipts where migration_id=%s", (rail.charlie_ledger.MIGRATION_ID,))
        db.execute("delete from app_private.migration_log where migration_id=%s", (rail.charlie_ledger.MIGRATION_ID,))
    before=snapshot()
    with patch.object(index,'prepare_index') as prepare:
        with pytest.raises(RuntimeError,match='rootline_accounting_index_predecessor_not_applied:'+rail.charlie_ledger.MIGRATION_ID):
            rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
        prepare.assert_not_called()
    assert snapshot()==before
    with accounting.connect() as db:
        assert db.execute('show session_replication_role').fetchone()[0]=='origin'
        assert not index.verify_index(db,required=False,migration_id=ITEM.migration_id)
