"""Exact additive reassessment_pending index lifecycle on the existing migration rail."""
from copy import deepcopy
from pathlib import Path
import hashlib,re
import psycopg
import pytest
from psycopg.pq import TransactionStatus
from scripts import rootline_accounting_index as index,run_render_production_migrations as rail
from tests.test_rootline_restoration_index_migration import IndexConnection

ITEM=next(item for item in rail.ALLOWLIST if item.migration_id==index.REASSESSMENT_MIGRATION_ID)
PREFIX=rail.ALLOWLIST[:rail.ALLOWLIST.index(ITEM)]


@pytest.fixture(autouse=True)
def reassessment_pending_prefix_only():
    with patch.object(rail, "ALLOWLIST", PREFIX + (ITEM,)):
        yield


def test_closed_registration_verification_only_sql_and_existing_runner():
    assert len(PREFIX)==18 and PREFIX[-1].migration_id==index.CONTAINMENT_MIGRATION_ID
    assert ITEM.migration_id not in (*rail.BASELINE_ELIGIBLE_IDS,*rail.LEGACY_ADOPTION_RECEIPT_IDS)
    text=rail._load_sql(ITEM)
    assert hashlib.sha256(text.encode()).hexdigest()==ITEM.sha256
    assert index.REASSESSMENT_EXPECTED_DEFINITION.replace("'","''") in text
    assert index.REASSESSMENT_DESCRIPTION in text
    stripped=re.sub(r"'(?:''|[^'])*'","''",text)
    assert 'CREATE INDEX' not in stripped and 'DROP ' not in stripped
    assert all(flag in text for flag in ('indisvalid','indisready','indislive'))
    from scripts.apply_supabase_migration import prepare_index
    assert prepare_index is index.prepare_index

@pytest.mark.parametrize('position,value',[(0,'r'),(1,'wrong'),(2,False),(3,False),(4,False)])
def test_wrong_or_invalid_existing_object_never_rebuilt(position,value):
    c=IndexConnection(index.REASSESSMENT_MIGRATION_ID,existing=True)
    row=list(c.row);row[position]=value;c.row=tuple(row)
    with pytest.raises(RuntimeError,match='definition_or_state_mismatch'):index.prepare_index(c,index.REASSESSMENT_MIGRATION_ID)
    assert not any(query==c.create or 'DROP ' in query for query,_ in c.calls)


def test_concurrent_prepare_once_restore_timeouts_and_failed_build_no_retry():
    c=IndexConnection(index.REASSESSMENT_MIGRATION_ID)
    assert index.prepare_index(c,index.REASSESSMENT_MIGRATION_ID)=='created_exact_valid'
    assert index.prepare_index(c,index.REASSESSMENT_MIGRATION_ID)=='existing_exact_valid'
    assert sum(query==c.create for query,_ in c.calls)==1
    assert c.settings=={'statement_timeout':300000,'lock_timeout':60000}
    failed=IndexConnection(index.REASSESSMENT_MIGRATION_ID);failed.fail_build=True
    with pytest.raises(RuntimeError,match='synthetic_build_failure'):index.prepare_index(failed,index.REASSESSMENT_MIGRATION_ID)
    assert failed.settings=={'statement_timeout':300000,'lock_timeout':60000}
    assert sum(query==failed.create for query,_ in failed.calls)==1
    assert not any('DROP ' in query for query,_ in failed.calls)

@pytest.mark.parametrize('autocommit,status',[(False,TransactionStatus.IDLE),(True,TransactionStatus.INTRANS)])
def test_owned_transaction_never_committed(autocommit,status):
    c=IndexConnection(index.REASSESSMENT_MIGRATION_ID);c.autocommit=autocommit;c.info.transaction_status=status
    with pytest.raises(RuntimeError,match='requires_idle_autocommit'):index.prepare_index(c,index.REASSESSMENT_MIGRATION_ID)
    assert c.calls==[]

@pytest.mark.parametrize('bad',[None,'definition','duplicate','invalid','unique','not_live'])
def test_only_exact_valid_prepared_addition_subtracted_from_previous_checkpoint(bad):
    c=IndexConnection(index.REASSESSMENT_MIGRATION_ID,existing=True)
    row=['public','sam_live_stock_conversation_review_events',index.REASSESSMENT_INDEX_NAME,False,False,True,True,index.REASSESSMENT_EXPECTED_DEFINITION]
    if bad=='definition':row[-1]='wrong'
    if bad=='invalid':row[5]=False
    if bad=='unique':row[3]=True
    if bad=='not_live':c.row=(*c.row[:4],False)
    other=['public','unrelated_table','unrelated_index',False,False,True,True,'unrelated definition']
    manifest={'columns':['unchanged'],'indexes':[other,row,row] if bad=='duplicate' else [other,row]};before=deepcopy(manifest)
    if bad:
        with pytest.raises(RuntimeError):rail._prior_catalog_without_prepared_restoration(c,manifest,migration_id=index.REASSESSMENT_MIGRATION_ID)
    else:
        assert rail._prior_catalog_without_prepared_restoration(c,manifest,migration_id=index.REASSESSMENT_MIGRATION_ID)=={'columns':['unchanged'],'indexes':[other]}
    assert manifest==before





from unittest.mock import patch
from tests.test_rootline_restoration_index_migration import ready_restoration,accounting_ready,predecessor,purpose_predecessor
from tests.test_rootline_camp_inventory_migration import ready_camp
from tests.test_rootline_auxiliary_inventory_migration import ready_auxiliary
from tests import test_rootline_accounting_index_migration as accounting
from tests import test_render_production_migration_rail as legacy

@pytest.fixture
def ready_reassessment_pending(ready_auxiliary):
    from tests.test_rootline_auxiliary_inventory_migration import PREFIX as auxiliary_prefix
    for end in range(len(auxiliary_prefix)+1,len(PREFIX)+1):
        with patch.object(rail,'ALLOWLIST',PREFIX[:end]):rail.run(legacy.DATABASE_URL,legacy.ENV)
    return True


def test_real_complete_rail_receipt_replay_and_historical_rows_preserved(ready_reassessment_pending):
    with accounting.connect() as c:
        before=accounting.state(c)
        before_catalog,_=rail._catalog_snapshot(c)
    first=rail.run(legacy.DATABASE_URL,legacy.ENV)
    assert first['reassessment_pending_index_preparation']=='created_exact_valid'
    with accounting.connect() as c:
        assert index.verify_index(c,migration_id=ITEM.migration_id)
        after=accounting.state(c);assert before[3]==after[3]
        after_catalog,_=rail._catalog_snapshot(c)
        assert rail._prior_catalog_without_prepared_restoration(c,after_catalog,migration_id=ITEM.migration_id)==before_catalog
        assert len(after[0])==len(before[0])+1 and all(row in after[0] for row in before[0])
        assert len(after[1])==len(before[1])+1 and all(row in after[1] for row in before[1])
        assert len(after[2])==len(before[2])+1 and all(row in after[2] for row in before[2])
        assert rail._verify_migration_log(c,ITEM.migration_id,required=True)==index.REASSESSMENT_DESCRIPTION
    second=rail.run(legacy.DATABASE_URL,legacy.ENV)
    assert second['reassessment_pending_index_preparation']=='existing_exact_valid'
    assert second['migrations'][-1]['receipt_id']==first['migrations'][-1]['receipt_id']
    with accounting.connect() as c:assert accounting.state(c)==after


def test_real_checkpoint_transaction_rollback_retains_only_prepared_index(ready_reassessment_pending):
    with accounting.connect() as c:before=accounting.state(c)
    original=rail._verify_migration_readback
    def fail(c,item):
        if item.migration_id==ITEM.migration_id:raise RuntimeError('synthetic_after_prepared_reassessment_pending')
        return original(c,item)
    with patch.object(rail,'_verify_migration_readback',fail):
        with pytest.raises(RuntimeError,match='migration_transaction_failed_and_rolled_back:.*reassessment_pending_index_may_persist'):rail.run(legacy.DATABASE_URL,legacy.ENV)
    with accounting.connect() as c:
        assert accounting.state(c)==before
        assert index.verify_index(c,migration_id=ITEM.migration_id)
    result=rail.run(legacy.DATABASE_URL,legacy.ENV)
    assert result['reassessment_pending_index_preparation']=='existing_exact_valid'


def test_real_concurrent_full_migration_runs_reuse_single_receipt(ready_reassessment_pending):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:rail.run(legacy.DATABASE_URL,legacy.ENV),range(2)))
    assert results[0]['migrations'][-1]['receipt_id']==results[1]['migrations'][-1]['receipt_id']


@pytest.mark.parametrize('attack',['wrong_definition','invalid','unready','not_live','unique'])
def test_real_mismatched_index_preserved_without_receipt_or_catalogue_mutation(ready_reassessment_pending,attack):
    with accounting.connect() as c:
        if attack=='wrong_definition':
            c.execute('create index '+index.REASSESSMENT_INDEX_NAME+' on '+index.TABLE_NAME+' (created_at)')
        elif attack=='unique':
            c.execute(index.REASSESSMENT_CREATE_SQL.replace('CREATE INDEX CONCURRENTLY','CREATE UNIQUE INDEX'))
        else:
            index.prepare_index(c,ITEM.migration_id)
            flag={'invalid':'indisvalid','unready':'indisready','not_live':'indislive'}[attack]
            c.execute('update pg_catalog.pg_index set '+flag+'=false where indexrelid=%s::regclass',('public.'+index.REASSESSMENT_INDEX_NAME,))
        before=accounting.state(c);catalogue=rail._catalog_snapshot(c)
    with pytest.raises(RuntimeError):rail.run(legacy.DATABASE_URL,legacy.ENV)
    with accounting.connect() as c:
        assert accounting.state(c)==before
        assert rail._catalog_snapshot(c)==catalogue


def test_real_unrelated_catalogue_drift_fails_before_index_build(ready_reassessment_pending):
    with accounting.connect() as c:
        c.execute('alter table public.irrigation_events add column synthetic_pending_drift text')
        before=accounting.state(c)
    with pytest.raises(RuntimeError):rail.run(legacy.DATABASE_URL,legacy.ENV)
    with accounting.connect() as c:
        assert not index.verify_index(c,required=False,migration_id=ITEM.migration_id)
        assert accounting.state(c)==before


def test_real_tighter_lock_limit_restored_and_invalid_build_never_retried(ready_reassessment_pending):
    from concurrent.futures import ThreadPoolExecutor
    import time
    with accounting.connect() as blocker, accounting.connect() as worker:
        worker.execute("set lock_timeout='200ms'")
        worker.execute("set statement_timeout='1500ms'")
        before=accounting.state(worker)
        with blocker.transaction():
            blocker.execute('lock table '+index.TABLE_NAME+' in share mode')
            with ThreadPoolExecutor(max_workers=1) as pool:
                start=time.monotonic();future=pool.submit(index.prepare_index,worker,ITEM.migration_id)
                with pytest.raises(psycopg.errors.LockNotAvailable):future.result(timeout=5)
                assert time.monotonic()-start<4
        assert worker.execute('show lock_timeout').fetchone()[0]=='200ms'
        assert worker.execute('show statement_timeout').fetchone()[0]=='1500ms'
        assert accounting.state(worker)==before
        row=worker.execute('select indisvalid from pg_index where indexrelid=to_regclass(%s)',('public.'+index.REASSESSMENT_INDEX_NAME,)).fetchone()
        if row is not None:
            assert not row[0]
            with pytest.raises(RuntimeError,match='definition_or_state_mismatch'):index.prepare_index(worker,ITEM.migration_id)
