"""Canonical Manager helper + verification SQL qualification on owned local PG16+.

This does not manufacture the 26-migration receipt/checkpoint predecessor and
therefore does NOT qualify the complete 26-to-27 production ceremony.
"""
from pathlib import Path
from urllib.parse import urlsplit
import hashlib
import pytest
import psycopg
from scripts import oom_manager_event_index as index
from scripts import run_render_production_migrations as rail
if __name__ != '__owned_native_qualification__':
    from tests import test_render_production_migration_rail as legacy

MANAGER_SOURCE = '202608170002_create_oom_manager_case_runtime.sql'
MANAGER_SHA256 = '5c54954f1cc3d50ae1d8065b161e6cc04337714c4211d1daf83e6cd6fd55af15'
FOUNDATION_SOURCE = '202605210001_foundation_migration_log.sql'
FOUNDATION_SHA256 = '1bf700f3499ed3170ac722c260cacd40262bfaf01cd6fbb9bde57d5c30d1d06e'


from unittest.mock import patch
if __name__ != '__owned_native_qualification__':
    from tests import test_charlie_email_migration_rail as email_tests
    from tests import test_charlie_mission_access_migration_rail as security
    for _fixture_name,_fixture_obj in vars(email_tests).items():
        if _fixture_name != 'clear_email_fixture' and (
            hasattr(_fixture_obj,'_fixture_function_marker') or hasattr(_fixture_obj,'_pytestfixturefunction')):
            globals()[_fixture_name]=_fixture_obj

ALL27=rail.ALLOWLIST
ALL26=ALL27[:-1]
ALL25=ALL26[:-1]


def _pinned_sql(name, digest):
    raw = (rail.REPO_ROOT/'supabase/migrations'/name).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == digest
    return raw.decode('utf-8')


def run_native_qualification(connect_factory, db_metadata):
    """No URL/env/target input: caller supplies only its owned connection port.

    The factory must return a new autocommit psycopg connection with startup
    connect_timeout3, statement3s, lock1s and idle-in-transaction10s. Every
    returned connection is independently checked and closed by this entry.
    No production/default target is selected; metadata is test custody only.
    """
    assert set(db_metadata) == {'database','hostaddr','port','role'}
    assert db_metadata['database'] == 'render_migration_rail_test'
    assert db_metadata['hostaddr'] == '127.0.0.1'
    assert type(db_metadata['port']) is int and 1024 <= db_metadata['port'] <= 65535
    assert isinstance(db_metadata['role'],str) and db_metadata['role']
    completed=[]
    def checked():
        db=connect_factory()
        try:
            assert db.autocommit is True
            assert (db.info.dbname,db.info.hostaddr,int(db.info.port),db.info.user) == (
                db_metadata['database'],db_metadata['hostaddr'],db_metadata['port'],db_metadata['role'])
            assert db.info.server_version >= 160000
            assert db.info.get_parameters()['connect_timeout'] == '3'
            settings=dict(db.execute("select name,setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout','idle_in_transaction_session_timeout')").fetchall())
            assert settings == {'statement_timeout':3000,'lock_timeout':1000,'idle_in_transaction_session_timeout':10000}
            return db
        except BaseException:
            db.close()
            raise
    def inventory(db):
        return db.execute("select to_jsonb(e) from only app_private.oom_manager_case_events e order by event_id").fetchall()
    def indexes(db):
        return db.execute("""select c.relname,pg_get_indexdef(i.indexrelid),i.indisvalid,i.indisready,i.indislive
            from pg_index i join pg_class c on c.oid=i.indexrelid
            where i.indrelid='app_private.oom_manager_case_events'::regclass order by c.relname""").fetchall()
    def expected_error(call,fragment):
        try:call()
        except RuntimeError as exc:
            assert fragment in str(exc)
        else:raise AssertionError('expected fixed refusal: '+fragment)
    sql=_pinned_sql(index.FILENAME,index.SQL_SHA256)
    with checked() as db:
        for name in ('oom_manager_cases','oom_manager_case_events','oom_manager_worker_cycles'):
            assert db.execute('select to_regclass(%s)',('app_private.'+name,)).fetchone()[0] is None
        assert db.execute("select to_regprocedure('app_private.reject_oom_manager_case_event_mutation()')").fetchone()[0] is None
        assert db.execute("select count(*) from pg_roles where rolname in ('anon','authenticated')").fetchone()[0] == 2
        db.execute(_pinned_sql(FOUNDATION_SOURCE,FOUNDATION_SHA256))
        assert db.execute('select count(*) from app_private.migration_log where migration_id=%s',(index.MIGRATION_ID,)).fetchone()[0]==0
        db.execute(_pinned_sql(MANAGER_SOURCE,MANAGER_SHA256))
        db.execute("""insert into app_private.oom_manager_cases
          (case_id,dedupe_key,specialist,urgency,status,evidence_digest,evidence_refs,summary,next_action,next_reassessment_at,generation,created_at,updated_at)
          values('SYNTHETIC-OLD-UNRESOLVED','SYNTHETIC-OLD-UNRESOLVED','ROOTLINE','watch','open',repeat('a',64),'["synthetic"]','synthetic','hold',now()-interval '400 days',2,now()-interval '800 days',now()-interval '400 days')""")
        db.execute("""insert into app_private.oom_manager_case_events(event_id,case_id,generation,event_type,event_payload,occurred_at)
          values('SYNTHETIC-OLDER-EPOCH','SYNTHETIC-OLD-UNRESOLVED',1,'created','{}',now()-interval '800 days'),
                ('SYNTHETIC-OLD-CURRENT','SYNTHETIC-OLD-UNRESOLVED',2,'contained','{"reason":"synthetic unresolved hold"}',now()-interval '400 days')""")
        before=inventory(db);old_indexes=indexes(db)
        assert index.verify_target(db) and not index.verify_index(db,required=False)
        expected_error(lambda:index.verify_index(db),'_missing')
        completed.append('native_missing_index_and_canonical_target')
        with db.transaction():
            expected_error(lambda:index.prepare_index(db,rail._catalog_snapshot),'requires_idle_autocommit')
        completed.append('native_active_transaction_refused')
        prepared=index.prepare_index(db,rail._catalog_snapshot)
        assert prepared['status']=='created_exact_valid'
        assert inventory(db)==before and index.verify_index(db)
        added=indexes(db)
        assert len(added)==len(old_indexes)+1 and all(row in added for row in old_indexes)
        assert dict(db.execute("select name,setting::integer from pg_settings where name in ('statement_timeout','lock_timeout')").fetchall()) == {'statement_timeout':3000,'lock_timeout':1000}
        completed.append('native_concurrent_build_preserves_history_original_indexes_and_caps')
        # Prepared SHA rejects a changed new-scope catalog before any receipt.
        try:
            with db.transaction():
                db.execute('alter table app_private.oom_manager_case_events set (fillfactor=90)')
                expected_error(lambda:index.verify_prepared_catalog(db,prepared,rail._catalog_snapshot),'prepared_catalog_drift')
                raise RuntimeError('synthetic_gap_rollback')
        except RuntimeError as exc:assert str(exc)=='synthetic_gap_rollback'
        assert index.verify_prepared_catalog(db,prepared,rail._catalog_snapshot)
        completed.append('native_prepared_gap_drift_rejected_and_rolled_back')
        with db.transaction():
            assert index.lock_prepared_catalog(db,prepared,rail._catalog_snapshot)
            writer=checked()
            try:
                writer.execute('begin')
                writer.execute("insert into app_private.oom_manager_case_events(event_id,case_id,generation,event_type,event_payload) values('SYNTHETIC-DML-PROOF','SYNTHETIC-OLD-UNRESOLVED',2,'heartbeat','{}')")
            finally:
                try:writer.rollback()
                finally:writer.close()
            contender=checked()
            try:
                try:contender.execute('create index synthetic_manager_conflicting_ddl on app_private.oom_manager_case_events(generation)')
                except psycopg.errors.LockNotAvailable:pass
                else:raise AssertionError('conflicting DDL was not contained by owned table lock')
            finally:contender.close()
            assert index.verify_prepared_catalog(db,prepared,rail._catalog_snapshot)
        assert inventory(db)==before
        assert db.execute("select to_regclass('app_private.synthetic_manager_conflicting_ddl')").fetchone()[0] is None
        assert dict(db.execute("select name,setting::integer from pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())=={'statement_timeout':3000,'lock_timeout':1000}
        completed.append('native_prepared_lock_permits_DML_refuses_conflicting_DDL_restores_local_caps')
        # First-custody source-contract negatives, each restored by rollback.
        for ddl,reason in (
            ('alter table app_private.oom_manager_case_events alter column event_type type text collate "C"','exact_columns_required'),
            ('alter table app_private.oom_manager_case_events drop constraint oom_manager_case_events_generation_check; alter table app_private.oom_manager_case_events add constraint oom_manager_case_events_generation_check check(generation>=0)','exact_constraints_required'),
            ('alter table app_private.oom_manager_case_events drop constraint oom_manager_case_events_case_id_fkey; alter table app_private.oom_manager_case_events add constraint oom_manager_case_events_case_id_fkey foreign key(case_id) references app_private.oom_manager_cases(case_id) on delete cascade','exact_constraints_required'),
            ('alter function app_private.reject_oom_manager_case_event_mutation() stable','append_only_guard_required'),
        ):
            try:
                with db.transaction():
                    db.execute(ddl)
                    expected_error(lambda:index.verify_target(db),reason)
                    raise RuntimeError('synthetic_target_drift_rollback')
            except RuntimeError as exc:assert str(exc)=='synthetic_target_drift_rollback'
        assert index.verify_target(db) and index.verify_prepared_catalog(db,prepared,rail._catalog_snapshot)
        completed.append('native_column_CHECK_FK_function_posture_drift_refused')
        try:
            with db.transaction():
                db.execute(sql)
                raise RuntimeError('synthetic_receipt_transaction_failure')
        except RuntimeError as exc:
            assert str(exc)=='synthetic_receipt_transaction_failure'
        assert db.execute('select count(*) from app_private.migration_log where migration_id=%s',(index.MIGRATION_ID,)).fetchone()[0]==0
        assert index.verify_index(db) and inventory(db)==before
        completed.append('native_verification_log_rollback_leaves_only_prepared_index')
        with db.transaction():db.execute(sql)
        first_log=db.execute('select to_jsonb(l) from app_private.migration_log l where migration_id=%s',(index.MIGRATION_ID,)).fetchone()
        assert rail._verify_migration_readback(db,rail.ALLOWLIST[-1])=={'index_exact_valid_ready_live':True,'migration_log_present':True}
        assert index.prepare_index(db,rail._catalog_snapshot)['status']=='existing_exact_valid'
        with db.transaction():db.execute(sql)
        assert db.execute('select to_jsonb(l) from app_private.migration_log l where migration_id=%s',(index.MIGRATION_ID,)).fetchone()==first_log
        assert inventory(db)==before and indexes(db)==added
        completed.append('native_SQL_replay_and_readback_no_history_or_log_mutation')
        try:db.execute("delete from app_private.oom_manager_case_events where event_id='SYNTHETIC-OLD-CURRENT'")
        except psycopg.Error as exc:assert exc.sqlstate=='P0001'
        else:raise AssertionError('append-only guard did not reject delete')
        assert inventory(db)==before
        completed.append('native_append_only_guard_retained')
        # Deliberate local fixture perturbations, never runner recovery or rollback.
        db.execute('drop index app_private.oom_manager_case_events_generation_idx')
        db.execute('create index oom_manager_case_events_generation_idx on app_private.oom_manager_case_events(occurred_at)')
        wrong=indexes(db)
        expected_error(lambda:index.prepare_index(db,rail._catalog_snapshot),'definition_or_state_mismatch')
        assert indexes(db)==wrong and inventory(db)==before
        db.execute('drop index app_private.oom_manager_case_events_generation_idx')
        completed.append('native_wrong_definition_held_without_automatic_repair')
        # Real failed concurrent build: no superuser/catalog mutation or fake state.
        original_statement=int(db.execute("select setting::integer from pg_catalog.pg_settings where name='statement_timeout'").fetchone()[0])
        cancelled=False
        held_writer=None
        try:
            held_writer=checked()
            held_writer.execute('begin')
            held_writer.execute("insert into app_private.oom_manager_case_events(event_id,case_id,generation,event_type,event_payload) values('SYNTHETIC-INVALID-WRITER','SYNTHETIC-OLD-UNRESOLVED',2,'heartbeat','{}')")
            temporary_statement=min(original_statement,100) if original_statement else 100
            db.execute('select pg_catalog.set_config(%s,%s,false)',('statement_timeout',str(temporary_statement)))
            assert int(db.execute("select setting::integer from pg_catalog.pg_settings where name='statement_timeout'").fetchone()[0])==temporary_statement
            try:db.execute(index.CREATE_SQL)
            except psycopg.errors.QueryCanceled as exc:
                assert exc.sqlstate=='57014'
                cancelled=True
        finally:
            try:
                if held_writer is not None:
                    try:held_writer.rollback()
                    finally:held_writer.close()
            finally:
                db.execute('select pg_catalog.set_config(%s,%s,false)',('statement_timeout',str(original_statement)))
                assert int(db.execute("select setting::integer from pg_catalog.pg_settings where name='statement_timeout'").fetchone()[0])==original_statement
        assert cancelled,'fixture requires genuine cancelled concurrent build; no retry'
        observed=index._index_state(db,index.INDEX_NAME)
        assert observed is not None and observed[2] is False and type(observed[3]) is bool and observed[4] is True,'fixture did not leave the required actual invalid index'
        wanted=list(index._expected_index(index.EXPECTED_DEFINITION,
            ('case_id','generation','occurred_at','event_id'),
            ('pg_catalog.text_ops','pg_catalog.int8_ops','pg_catalog.timestamptz_ops','pg_catalog.text_ops'),
            ('pg_catalog.default',None,None,'pg_catalog.default')))
        wanted[2]=False
        wanted[3]=observed[3]
        assert tuple(observed)==tuple(wanted),'invalid object is not the exact selected index'
        assert inventory(db)==before
        invalid=indexes(db)
        expected_error(lambda:index.prepare_index(db,rail._catalog_snapshot),'definition_or_state_mismatch')
        assert indexes(db)==invalid and inventory(db)==before
        db.execute('drop index app_private.oom_manager_case_events_generation_idx')
        completed.append('native_invalid_build_held_without_automatic_drop_or_retry')
        db.execute("set lock_timeout='100ms'")
        blocker=checked()
        try:
            blocker.execute('begin')
            blocker.execute('lock table app_private.oom_manager_case_events in access exclusive mode')
            try:index.prepare_index(db,rail._catalog_snapshot)
            except psycopg.errors.LockNotAvailable:pass
            else:raise AssertionError('busy table did not hit stricter lock cap')
        finally:
            try:blocker.rollback()
            finally:blocker.close()
        assert dict(db.execute("select name,setting::integer from pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())=={'statement_timeout':3000,'lock_timeout':100}
        assert inventory(db)==before
        completed.append('native_busy_build_restores_stricter_cap_and_history')
        # A concurrent timeout is allowed to leave an invalid object. Never drop it
        # here or retry; the owning disposable cluster is later reaped by its parent.
        residual=db.execute("select c.relkind,i.indisvalid,i.indisready,i.indislive from pg_class c left join pg_index i on i.indexrelid=c.oid join pg_namespace n on n.oid=c.relnamespace where n.nspname='app_private' and c.relname=%s",(index.INDEX_NAME,)).fetchone()
        return {'status':'SCOPED_CANONICAL_HELPER_SQL_PASS_NOT_FULL27_CEREMONY',
            'completed':completed,'server_version_num':db.info.server_version,
            'event_rows_preserved':len(before),'original_indexes_retained':all(row in indexes(db) for row in old_indexes),
            'post_busy_build_index_state':None if residual is None else list(residual),
            'full26_to27_native_qualified':False,'production_qualified':False}


def test_canonical_manager_helper_and_SQL_native():
    """Collected AuditRails native entry, existing disposable target only."""
    if not legacy.DATABASE_URL:
        pytest.skip('explicit existing disposable migration database not configured')
    target=urlsplit(legacy.DATABASE_URL)
    assert target.scheme in {'postgres','postgresql'}
    assert target.hostname in {'127.0.0.1','localhost'} and target.path=='/render_migration_rail_test'
    assert not target.fragment
    def factory():
        return psycopg.connect(legacy.DATABASE_URL,hostaddr='127.0.0.1',connect_timeout=3,
            autocommit=True,options='-c statement_timeout=3000 -c lock_timeout=1000 -c idle_in_transaction_session_timeout=10000')
    with factory() as db:
        metadata={'database':db.info.dbname,'hostaddr':db.info.hostaddr,'port':int(db.info.port),'role':db.info.user}
    result=run_native_qualification(factory,metadata)
    assert result['status']=='SCOPED_CANONICAL_HELPER_SQL_PASS_NOT_FULL27_CEREMONY'
    assert len(result['completed'])==12


def _published_outbox_prerequisites(db):
    """Only published fixture objects, before outbox enters checkpoint25."""
    executive=_pinned_sql('202607170001_create_charlie_executive_control_plane.sql',
        '08d5156bd35ef55a99ae81a3b08a3b4aa82db850854310e2b5d21a8558f201cc')
    statement='create index if not exists idx_charlie_outbox_status_next on public.charlie_notification_outbox(status, next_attempt_at);'
    assert executive.count(statement)==1
    assert db.execute("select to_regclass('public.idx_charlie_outbox_status_next')").fetchone()[0] is None
    assert db.execute("select count(*) from pg_trigger where tgrelid='public.charlie_notification_outbox'::regclass and not tgisinternal").fetchone()[0]==0
    guard=rail._load_sql(rail.ROOTLINE_SUPERSESSION_GUARD_SOURCE)
    assert hashlib.sha256(guard.encode()).hexdigest()=='1c31d0299c86e0d1afd2638b3ec857bdc7a14c123e21cd666c12820236e579f1'
    start=guard.index('create or replace function public.reject_superseded_pig_fact()')
    definition=guard[start:guard.index('\n$$;',start)+len('\n$$;')]
    body=definition.split('as $$',1)[1].rsplit('$$;',1)[0].encode()
    assert len(body)==555 and hashlib.sha256(body).hexdigest()=='ee6f8f45550a8b920739e08bd103e62e53f27447c4eca08731a8afd7ed019fa9'
    function=db.execute("select to_regprocedure('public.reject_superseded_pig_fact()')").fetchone()[0]
    dependency=db.execute("select to_regclass('public.litter_cohort_dispositions')").fetchone()[0]
    if function is None and dependency is None:
        db.execute('create table public.litter_cohort_dispositions(pig_id text primary key)')
        db.execute(definition)
    elif function is None or dependency is None:
        raise AssertionError('partial existing supersession fixture refused')
    # No replacement, ACL changes or profile waiver on an existing object.
    rail._rootline_supersession_guard(db)
    db.execute(statement)
    db.execute('create trigger reject_superseded_pig_fact before insert or update or delete on public.charlie_notification_outbox for each row execute function public.reject_superseded_pig_fact()')
    assert db.execute("select pg_get_indexdef('public.idx_charlie_outbox_status_next'::regclass)").fetchone()[0]=='CREATE INDEX idx_charlie_outbox_status_next ON public.charlie_notification_outbox USING btree (status, next_attempt_at)'


@pytest.fixture
def manager_normal_prefix(request):
    """PG17 hosted full ceremony. No historical predicate/fixture modifications."""
    if not legacy.DATABASE_URL:
        pytest.skip('existing isolated render_migration_rail_test not configured')
    policy_owned=False
    policy_creation_uncertain=False
    worker_owned=False
    worker_creation_uncertain=False
    def cleanup():
        nonlocal policy_owned,worker_owned
        if policy_creation_uncertain or worker_creation_uncertain:
            raise AssertionError('fixture creation outcome uncertain; reconciliation required')
        with security.db() as db:
            policy=db.execute("select to_regclass('public.charlie_delegation_policies')").fetchone()[0]
            worker=db.execute("select to_regclass('app_private.charlie_executive_worker_state')").fetchone()[0]
            if (policy is not None) != policy_owned or (worker is not None) != worker_owned:
                raise AssertionError('preexisting, unowned or missing fixture relation refused')
            if worker_owned:
                assert policy_owned
                assert db.execute('select count(*) from app_private.charlie_executive_worker_state').fetchone()[0]==0
                db.execute('drop table app_private.charlie_executive_worker_state')
            if policy_owned:
                assert db.execute('select count(*) from public.charlie_delegation_policies').fetchone()[0]==0
                db.execute('drop table public.charlie_delegation_policies')
            # Same disposable-only cleanup as the existing email fixture,
            # plus this fixture's outbox. No CASCADE or unowned new-object drop.
            db.execute('drop table if exists public.charlie_email_sources,app_private.charlie_gmail_oauth_states,app_private.charlie_gmail_connections')
            db.execute('drop table if exists public.charlie_admin_work_items')
            db.execute('drop table if exists public.charlie_notification_outbox')
        policy_owned=False
        worker_owned=False
    cleanup()
    def build(end):
        nonlocal policy_owned,policy_creation_uncertain,worker_owned,worker_creation_uncertain
        assert end in (25,26)
        assert not policy_owned and not worker_owned
        request.getfixturevalue('applied24')
        with security.db() as db:
            assert db.execute("select to_regclass('public.charlie_delegation_policies')").fetchone()[0] is None
            executive=_pinned_sql('202607170001_create_charlie_executive_control_plane.sql',
                '08d5156bd35ef55a99ae81a3b08a3b4aa82db850854310e2b5d21a8558f201cc')
            marker='create table if not exists public.charlie_delegation_policies ('
            assert executive.count(marker)==1
            start=executive.index(marker)
            policy_sql=executive[start:executive.index('\n);',start)+len('\n);')]
            assert len(policy_sql.encode())==797
            assert hashlib.sha256(policy_sql.encode()).hexdigest()=='0f958d153af9e2b5c857c7bc648cd021ca20645db3d357c65aa72721312abd5e'
            policy_creation_uncertain=True
            db.execute(policy_sql)
            _published_outbox_prerequisites(db)
        policy_owned=True
        policy_creation_uncertain=False
        with patch.object(rail,'ALLOWLIST',ALL25):
            result25=rail.run(legacy.DATABASE_URL,legacy.ENV)
        assert result25['migrations'][-1]['receipt_identity']['ordinal']==25
        if end==26:
            with security.db() as db:
                assert db.execute("select to_regclass('app_private.charlie_executive_worker_state')").fetchone()[0] is None
            worker_creation_uncertain=True
            with patch.object(rail,'ALLOWLIST',ALL26):
                result26=rail.run(legacy.DATABASE_URL,legacy.ENV)
            assert result26['migrations'][-1]['receipt_identity']['ordinal']==26
            assert result26['migrations'][-1]['outcome']=='applied'
            with security.db() as db:
                assert db.execute("select to_regclass('app_private.charlie_executive_worker_state')").fetchone()[0] is not None
            worker_owned=True
            worker_creation_uncertain=False
        with security.db() as db:
            assert not db.execute('select to_regclass(%s)',(index.TABLE_NAME,)).fetchone()[0]
            db.execute(_pinned_sql(MANAGER_SOURCE,MANAGER_SHA256))
            db.execute("""insert into app_private.oom_manager_cases
              (case_id,dedupe_key,specialist,urgency,status,evidence_digest,evidence_refs,summary,next_action,next_reassessment_at,generation,created_at)
              values('SYNTHETIC-RAIL-OLD','SYNTHETIC-RAIL-OLD','ROOTLINE','watch','contained',repeat('b',64),'["synthetic"]','synthetic held','hold',now()-interval '400 days',2,now()-interval '800 days')""")
            db.execute("""insert into app_private.oom_manager_case_events(event_id,case_id,generation,event_type,event_payload,occurred_at)
              values('SYNTHETIC-RAIL-PRIOR','SYNTHETIC-RAIL-OLD',1,'created','{}',now()-interval '800 days'),
                    ('SYNTHETIC-RAIL-CURRENT','SYNTHETIC-RAIL-OLD',2,'contained','{}',now()-interval '400 days')""")
        return end
    try:
        with patch.object(rail,'ALLOWLIST',ALL27):yield build
    finally:cleanup()


def _full_state():
    result=security.state()
    with security.db() as db:
        result['manager_cases']=db.execute('select to_jsonb(c) from app_private.oom_manager_cases c order by case_id').fetchall()
        result['manager_history']=db.execute('select to_jsonb(e) from app_private.oom_manager_case_events e order by event_id').fetchall()
        result['rootline_history']=db.execute('select to_jsonb(e) from public.irrigation_events e order by irrigation_event_id').fetchall()
    return result


def test_full27_real_receipt_checkpoint_replay_and_history(manager_normal_prefix):
    manager_normal_prefix(26)
    _assert_full27_apply_and_replay(_full_state())


class TestHistoricalOrdinal27:
    @pytest.fixture
    def predecessor(self, purpose_predecessor):
        # Only this class selects the real legacy adoption instead of the clean reset.
        return purpose_predecessor

    def test_full27_anchored_legacy_history_and_replay(self, manager_normal_prefix):
        manager_normal_prefix(26)
        before=_full_state()
        self._assert_legacy_history(before, ALL26)
        after=_assert_full27_apply_and_replay(before)
        self._assert_legacy_history(after, ALL27)

    @staticmethod
    def _assert_legacy_history(state, items):
        import json
        from datetime import datetime, timezone

        ((baseline,),)=state['baselines']
        assert baseline['migration_ids_json']==[items[3].migration_id]
        assert baseline['migration_checksums_json']=={items[3].migration_id:items[3].sha256}
        receipts={row['migration_id']:row for row, in state['receipts']}
        anchors={row['receipt_id']:row['identity_sha256'] for row, in state['anchors']}
        assert len(state['receipts'])==len(receipts)==len(state['anchors'])==len(anchors)==len(items)-1
        assert set(receipts)=={item.migration_id for item in items if item!=items[3]}
        assert set(anchors)=={row['receipt_id'] for row in receipts.values()}
        for position,item in enumerate(items,1):
            if position==4:
                continue
            row=receipts[item.migration_id]
            assert row['ordinal']==((1,1,2)[position-1] if position<=3 else position)
            assert row['outcome']=='applied' and row['error_class'] is None
            assert row['migration_filename']==item.filename and row['migration_sha256']==item.sha256
            assert row['render_service_id']==legacy.ENV['RENDER_SERVICE_ID']
            applied=datetime.fromisoformat(row['applied_at']).astimezone(timezone.utc)
            identity=dict(row,applied_at=applied.isoformat(timespec='microseconds'))
            raw=json.dumps(identity,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()
            assert anchors[row['receipt_id']]==hashlib.sha256(raw).hexdigest()


def _assert_full27_apply_and_replay(before):
    first=rail.run(legacy.DATABASE_URL,legacy.ENV)
    assert first['manager_event_index_preparation']['status']=='created_exact_valid'
    assert first['migrations'][-1]['outcome']=='applied'
    assert first['migrations'][-1]['receipt_identity']['ordinal']==27
    assert first['prior_catalog_checkpoint']['allowlist']==rail._allowlist_payload(ALL26)
    after=_full_state()
    for key in ('receipts','anchors','checkpoints','logs'):
        assert len(after[key])==len(before[key])+1
        assert all(row in after[key] for row in before[key])
    for key in ('history','baselines','manager_cases','manager_history','rootline_history','access'):
        assert after[key]==before[key]
    replay=rail.run(legacy.DATABASE_URL,legacy.ENV)
    assert replay['migrations'][-1]['outcome']=='already_applied'
    assert replay['migrations'][-1]['receipt_id']==first['migrations'][-1]['receipt_id']
    assert _full_state()==after
    with security.db() as db:
        assert len(rail._verify_catalog_checkpoint(db,service_id=legacy.ENV['RENDER_SERVICE_ID'])['allowlist'])==27
        assert index.verify_target(db) and index.verify_index(db)
    return after


def test_full27_missing26_refuses_before_new_index_DDL(manager_normal_prefix):
    manager_normal_prefix(25)
    before=_full_state()
    with pytest.raises(RuntimeError,match='manager_index_predecessor_not_applied'):
        rail.run(legacy.DATABASE_URL,legacy.ENV)
    assert _full_state()==before
    with security.db() as db:assert not index.verify_index(db,required=False)


def test_full27_readback_failure_rolls_back_receipt_log_checkpoint_only_index_persists(manager_normal_prefix):
    manager_normal_prefix(26)
    before=_full_state()
    original=rail._verify_migration_readback
    def fail(db,item,**kwargs):
        result=original(db,item,**kwargs)
        if item.migration_id==index.MIGRATION_ID:raise RuntimeError('synthetic27_readback_failure')
        return result
    with patch.object(rail,'_verify_migration_readback',side_effect=fail):
        with pytest.raises(RuntimeError,match='migration_transaction_failed_and_rolled_back'):
            rail.run(legacy.DATABASE_URL,legacy.ENV)
    assert _full_state()==before
    with security.db() as db:
        assert index.verify_index(db) and index.verify_target(db)
        assert db.execute('select count(*) from app_private.production_migration_receipts where migration_id=%s',(index.MIGRATION_ID,)).fetchone()[0]==0
