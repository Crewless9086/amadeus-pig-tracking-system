"""Fixed Manager27 contract/gate components; no DB or application startup."""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
import hashlib
import pytest
from psycopg.pq import TransactionStatus
from scripts import oom_manager_event_index as index
from scripts import run_render_production_migrations as rail

ALL = rail.ALLOWLIST
PREFIX = ALL[:-1]
ITEM = ALL[-1]


class GateDB:
    def __init__(self, applied=None, missing_table=False):
        self.applied = {x.migration_id for x in PREFIX} if applied is None else set(applied)
        self.sql = []
        self.missing_table = missing_table
    def transaction(self):
        return nullcontext()
    def execute(self, sql, params=()):
        self.sql.append((sql, params))
        if 'to_regclass' in sql:
            value = not self.missing_table
        elif 'select exists(select 1 from app_private.production_migration_receipts' in sql:
            value = params[0] in self.applied
        else:
            raise AssertionError('unexpected gate fake SQL')
        return SimpleNamespace(fetchone=lambda: (value,))


def gate(monkeypatch, db=None, *, checkpoint=None, receipt_fault=False):
    calls = []
    db = db or GateDB()
    for name in ('_verify_private_schema', '_verify_receipt_guard'):
        monkeypatch.setattr(rail, name, lambda *a, **k: None)
    monkeypatch.setattr(rail, '_load_baseline', lambda *a: None)
    monkeypatch.setattr(rail, '_verify_catalog_checkpoint', lambda *a, **k: {
        'allowlist': rail._allowlist_payload(PREFIX) if checkpoint is None else checkpoint})
    monkeypatch.setattr(rail, '_verify_receipt_row', lambda db, item, ordinal, **k:
        calls.append(('receipt', item.migration_id, ordinal, k)) or {'identity_anchor_missing': receipt_fault})
    monkeypatch.setattr(rail, '_verify_migration_precondition', lambda db, item, **k: calls.append(('pre', item.migration_id, k)))
    monkeypatch.setattr(rail, '_verify_migration_readback', lambda db, item: calls.append(('read', item.migration_id)))
    monkeypatch.setattr(rail, '_verify_migration_log', lambda *a, **k: calls.append(('log', a[1], k)))
    monkeypatch.setattr(index, 'prepare_index', lambda db, reader: calls.append(('prepare', reader)) or 'prepared-fixed-only')
    return db, calls


def test_exact_prefix_SQL_identity_scope_and_unchanged_worker():
    assert len(ALL) == 27 and ITEM.migration_id == index.MIGRATION_ID
    assert rail._json_sha256(rail._allowlist_payload(PREFIX)) == index.PRIOR_PREFIX_SHA256
    assert hashlib.sha256(rail._load_sql(ITEM).encode()).hexdigest() == index.SQL_SHA256 == ITEM.sha256
    assert index.MIGRATION_ID not in rail.BASELINE_ELIGIBLE_IDS
    assert rail.EXPECTED_MIGRATION_LOG_DESCRIPTIONS[index.MIGRATION_ID] == index.DESCRIPTION
    prior = rail._rootline_catalog_scope(PREFIX)
    current = rail._rootline_catalog_scope()
    assert current == (prior[0]+[index.TABLE_NAME], prior[1]+[index.FUNCTION_NAME])
    assert 'CREATE INDEX' not in rail._load_sql(ITEM).split('DO $verify$',1)[0]
    assert 'CONCURRENTLY' not in rail._load_sql(ITEM)
    worker = (rail.REPO_ROOT/'modules/oom_sakkie/general_manager_worker.py').read_bytes()
    assert hashlib.sha256(worker).hexdigest() == '7fbfd444bd60b3086b0afbca479a6397d4693fcefab995ee2013e032ee0ec868'


def test_gate_verifies_every_current_prefix_receipt_and_readback_before_ddl(monkeypatch):
    db, calls = gate(monkeypatch)
    assert rail._prepare_manager_event_index(db, {}, service_id='srv-synthetic') == 'prepared-fixed-only'
    receipts = [c for c in calls if c[0] == 'receipt']
    assert [(c[1], c[2]) for c in receipts] == [(x.migration_id,i) for i,x in enumerate(PREFIX,1)]
    assert all(c[3] == dict(service_id='srv-synthetic',outcome='applied',create_anchor=False) for c in receipts)
    assert [c[1] for c in calls if c[0] == 'pre'] == [x.migration_id for x in PREFIX]
    assert [c[1] for c in calls if c[0] == 'read'] == [x.migration_id for x in PREFIX]
    assert calls[-1][0] == 'prepare'


@pytest.mark.parametrize('missing', range(26))
def test_missing_predecessor_never_batched(monkeypatch, missing):
    db, calls = gate(monkeypatch, GateDB({x.migration_id for i,x in enumerate(PREFIX) if i != missing}))
    with pytest.raises(RuntimeError, match='manager_index_predecessor_not_applied'):
        rail._prepare_manager_event_index(db, {}, service_id='srv-synthetic')
    assert not any(c[0] == 'prepare' for c in calls)


@pytest.mark.parametrize('kind', ['reorder','hash','extra','missing','tail'])
def test_exact27_source_identity_refuses_before_metadata(monkeypatch, kind):
    entries = list(ALL)
    if kind == 'reorder': entries[1],entries[2] = entries[2],entries[1]
    if kind == 'hash': entries[2] = rail.AllowedMigration(entries[2].migration_id,entries[2].filename,'0'*64)
    if kind == 'extra': entries.append(ITEM)
    if kind == 'missing': entries.pop(4)
    if kind == 'tail': entries[-1] = rail.AllowedMigration(ITEM.migration_id,ITEM.filename,'0'*64)
    monkeypatch.setattr(rail,'ALLOWLIST',tuple(entries))
    db = GateDB()
    with pytest.raises(RuntimeError,match='requires_exact26_prefix'):
        rail._prepare_manager_event_index(db,{},service_id='srv-synthetic')
    assert db.sql == []


@pytest.mark.parametrize('fault',['trust_table','anchor','checkpoint','baseline_transport','adoption_transport'])
def test_bad_custody_never_reaches_ddl(monkeypatch, fault):
    db,calls = gate(monkeypatch,GateDB(missing_table=fault=='trust_table'),
        checkpoint=[] if fault=='checkpoint' else None,receipt_fault=fault=='anchor')
    env = {'RENDER_MIGRATION_BASELINE_IDS':'unapproved'} if fault=='baseline_transport' else {
        'RENDER_MIGRATION_LEGACY_ADOPTION_JSON':'unapproved'} if fault=='adoption_transport' else {}
    with pytest.raises(RuntimeError):
        rail._prepare_manager_event_index(db,env,service_id='srv-synthetic')
    assert not any(c[0]=='prepare' for c in calls)


@pytest.mark.parametrize('ordinals, accepted', [
    ((1, 1, 2), True), ((1, 2, 3), True),
    ((1, 1, 3), False), ((1, 2, 2), False), ((2, 1, 2), False),
    ((1, 2, 1), False), ((1, 3, 2), False),
])
def test_adopted_fourth_baseline_checks_complete_anchored_order(monkeypatch, ordinals, accepted):
    baseline = PREFIX[3].migration_id
    db, calls = gate(monkeypatch, GateDB({m.migration_id for m in PREFIX} - {baseline}))
    monkeypatch.setattr(rail, '_load_baseline', lambda _: {'migration_ids': [baseline]})
    observed = []

    def verify(db, item, ordinal, **options):
        position = ALL.index(item) + 1
        assert options == dict(service_id='srv-synthetic', outcome='applied', create_anchor=False)
        assert ordinal == (None if position <= 3 else position)
        observed.append(position)
        stored = ordinals[position - 1] if position <= 3 else position
        return {'identity_anchor_missing': False, 'ordinal': stored}

    monkeypatch.setattr(rail, '_verify_receipt_row', verify)
    if accepted:
        assert rail._prepare_manager_event_index(db, {}, service_id='srv-synthetic') == 'prepared-fixed-only'
        assert observed == [1, 2, 3, *range(5, 27)]
        assert [c[1] for c in calls if c[0] == 'read'] == [PREFIX[i-1].migration_id for i in observed]
        assert calls[-1][0] == 'prepare'
    else:
        with pytest.raises(RuntimeError, match='manager_index_legacy_receipt_ordinal_mismatch'):
            rail._prepare_manager_event_index(db, {}, service_id='srv-synthetic')
        assert not any(c[0] == 'prepare' for c in calls)


def test_adoption_cannot_create_a_missing_anchor(monkeypatch):
    baseline = PREFIX[3].migration_id
    db, calls = gate(monkeypatch, GateDB({m.migration_id for m in PREFIX} - {baseline}), receipt_fault=True)
    monkeypatch.setattr(rail, '_load_baseline', lambda _: {'migration_ids': [baseline]})
    with pytest.raises(RuntimeError, match='legacy_migration_receipt_identity_unverifiable'):
        rail._prepare_manager_event_index(db, {}, service_id='srv-synthetic')
    assert calls == [('receipt', PREFIX[0].migration_id, None,
                      dict(service_id='srv-synthetic', outcome='applied', create_anchor=False))]


def test_replay_requires_27_receipt_and_matching_checkpoint(monkeypatch):
    db,calls=gate(monkeypatch,GateDB({x.migration_id for x in ALL}),checkpoint=rail._allowlist_payload())
    assert rail._prepare_manager_event_index(db,{},service_id='srv-synthetic') == 'prepared-fixed-only'
    assert len([c for c in calls if c[0]=='receipt'])==27
    db,calls=gate(monkeypatch,GateDB({x.migration_id for x in ALL}))
    with pytest.raises(RuntimeError,match='checkpoint'):
        rail._prepare_manager_event_index(db,{},service_id='srv-synthetic')
    assert not any(c[0]=='prepare' for c in calls)


class SettingsDB:
    autocommit=True
    info=SimpleNamespace(transaction_status=TransactionStatus.IDLE)
    def __init__(self,settings,fail=False,ack=True):
        self.settings=dict(settings);self.original=dict(settings);self.fail=fail;self.ack=ack
        self.built=False;self.build_settings=[];self.sql=[]
    def execute(self,sql,params=()):
        self.sql.append((sql,params))
        if 'set_config' in sql:
            self.settings[params[0]]=int(params[1]);return SimpleNamespace()
        if 'pg_settings' in sql:
            actual=dict(self.settings)
            if not self.ack and actual!=self.original:actual['lock_timeout']+=1
            return SimpleNamespace(fetchall=lambda:list(actual.items()))
        if sql==index.CREATE_SQL:
            self.build_settings.append(dict(self.settings))
            if self.fail:raise RuntimeError('synthetic_build_failure')
            self.built=True;return SimpleNamespace()
        raise AssertionError('unexpected helper fake SQL')


def helper_ports(monkeypatch,db,*,drift=False):
    monkeypatch.setattr(index,'verify_index',lambda db,required=True:db.built)
    monkeypatch.setattr(index,'verify_target',lambda db:True)
    row=['app_private','oom_manager_case_events',index.INDEX_NAME,False,False,True,True,index.EXPECTED_DEFINITION]
    def reader(db,**scope):
        assert scope==dict(relations=[index.TABLE_NAME],functions=[index.FUNCTION_NAME])
        manifest={'indexes':[row] if db.built else [],'other':'drift' if drift and db.built else 'preserved'}
        return manifest,rail._json_sha256(manifest)
    return reader


@pytest.mark.parametrize('settings',[
    {'statement_timeout':0,'lock_timeout':0},
    {'statement_timeout':1500,'lock_timeout':200},
    {'statement_timeout':300000,'lock_timeout':5000},
])
def test_caps_minimum_ack_restore_and_exact_only_catalog_delta(monkeypatch,settings):
    db=SettingsDB(settings);reader=helper_ports(monkeypatch,db)
    assert index.prepare_index(db,reader)['status']=='created_exact_valid'
    assert db.build_settings==[{'statement_timeout':min(settings['statement_timeout'] or 180000,180000),
        'lock_timeout':min(settings['lock_timeout'] or 1000,1000)}]
    assert db.settings==settings
    assert index.prepare_index(db,reader)['status']=='existing_exact_valid'
    assert len(db.build_settings)==1


@pytest.mark.parametrize('fault',['build','ack','catalog'])
def test_build_failure_no_retry_and_caps_restored(monkeypatch,fault):
    settings={'statement_timeout':6000,'lock_timeout':2000} if fault=='ack' else {'statement_timeout':2000,'lock_timeout':100}
    db=SettingsDB(settings,fail=fault=='build',ack=fault!='ack')
    reader=helper_ports(monkeypatch,db,drift=fault=='catalog')
    message='^oom_manager_generation_index_timeout_not_acknowledged$' if fault=='ack' else None
    with pytest.raises(RuntimeError,match=message):index.prepare_index(db,reader)
    if fault=='ack':
        assert db.build_settings==[]
        assert all(sql!=index.CREATE_SQL for sql,_ in db.sql)
    assert len(db.build_settings)<=1 and db.settings==db.original
    assert all('DROP' not in sql for sql,_ in db.sql)


def test_nonidle_refuses_before_any_metadata(monkeypatch):
    db=SettingsDB({'statement_timeout':0,'lock_timeout':0});db.autocommit=False
    with pytest.raises(RuntimeError,match='requires_idle_autocommit'):index.prepare_index(db,None)
    assert not db.sql


@pytest.mark.parametrize('statement,lock', [(0, 0), (360000, 3000), (3000, 20), (0, 30), (3000, 0)])
def test_manager_session_limits_precede_lock_and_preserve_stricter_defaults(statement, lock):
    db = SettingsDB({'statement_timeout': statement, 'lock_timeout': lock})
    expected = {'statement_timeout': min(statement or 180000, 180000),
                'lock_timeout': min(lock or 1000, 1000)}
    execute = db.execute
    snapshots = []

    def checked(sql, params=()):
        if 'pg_try_advisory_lock' in sql:
            snapshots.append(dict(db.settings))
            return SimpleNamespace(fetchone=lambda: (True,))
        return execute(sql, params)

    db.execute = checked
    rail._acquire_manager_migration_lock(db)
    assert snapshots == [expected]
    assert db.settings == expected


def test_manager_session_limit_mismatch_aborts_before_lock():
    db = SettingsDB({'statement_timeout': 0, 'lock_timeout': 0}, ack=False)
    with pytest.raises(RuntimeError, match='manager_index_session_timeout_not_acknowledged'):
        rail._acquire_manager_migration_lock(db)


def test_new_lock_wait_is_bounded_and_never_changes_old_lock_path(monkeypatch):
    db=SettingsDB({'statement_timeout':3000,'lock_timeout':20})
    old=db.execute
    db.execute=lambda sql,params=(): SimpleNamespace(fetchone=lambda:(False,)) if 'pg_try_advisory_lock' in sql else old(sql,params)
    times=iter([0.0,0.01,0.021]);sleeps=[]
    monkeypatch.setattr(rail.time,'monotonic',lambda:next(times))
    monkeypatch.setattr(rail.time,'sleep',lambda s:sleeps.append(s))
    with pytest.raises(RuntimeError,match='migration_lock_busy:manager_event_index:no_changes'):
        rail._acquire_manager_migration_lock(db)
    assert sleeps==[0.01] and db.settings==db.original


def test_actual_checkpoint_functions_keep26_scope_and_add27_only():
    from tests import test_charlie_ceo_migration_rail_unit as historical
    ns,_,prefix,ceo_entry=historical.namespace()
    prefix26=prefix+[ceo_entry]
    manager_entry=SimpleNamespace(migration_id=index.MIGRATION_ID,filename=index.FILENAME,sha256=index.SQL_SHA256)
    ns['ALLOWLIST']=tuple(prefix26+[manager_entry])
    old_row,seen=historical.checkpoint_setup(ns,prefix26)
    assert ns['_verify_catalog_checkpoint'](historical.FakeCheckpointConnection(old_row),service_id='srv-synthetic')['allowlist']==ns['_allowlist_payload'](prefix26)
    assert index.TABLE_NAME not in seen[-1]['scope']['relations']
    assert index.FUNCTION_NAME not in seen[-1]['scope']['functions']
    db=historical.FakeCheckpointConnection()
    created=ns['_ensure_catalog_checkpoint'](db,commit='a'*40,service_id='srv-synthetic',instance_id='instance-synthetic')
    assert created['created_now'] and db.insertions==1
    verified=ns['_verify_catalog_checkpoint'](db,service_id='srv-synthetic')
    assert len(verified['allowlist'])==27
    assert index.TABLE_NAME in seen[-1]['scope']['relations']
    assert index.FUNCTION_NAME in seen[-1]['scope']['functions']
    assert not ns['_ensure_catalog_checkpoint'](db,commit='a'*40,service_id='srv-synthetic',instance_id='instance-synthetic')['created_now']


@pytest.mark.parametrize('field,name',[
    ('relations',index.TABLE_NAME),('functions',index.FUNCTION_NAME),
])
def test_actual27_checkpoint_cannot_omit_new_scope(field,name):
    from tests import test_charlie_ceo_migration_rail_unit as historical
    ns,_,prefix,ceo_entry=historical.namespace()
    manager_entry=SimpleNamespace(migration_id=index.MIGRATION_ID,filename=index.FILENAME,sha256=index.SQL_SHA256)
    ns['ALLOWLIST']=tuple(prefix+[ceo_entry,manager_entry])
    row,_=historical.checkpoint_setup(ns,list(ns['ALLOWLIST']))
    manifest=deepcopy(row[4]);manifest['scope'][field].remove(name)
    bad=(*row[:3],ns['_json_sha256'](manifest),manifest,*row[5:])
    with pytest.raises(RuntimeError,match='migration_catalog_checkpoint_scope_mismatch'):
        ns['_verify_catalog_checkpoint'](historical.FakeCheckpointConnection(bad),service_id='srv-synthetic')


@pytest.mark.parametrize('bad',[None,{}, {'status':'created_exact_valid','catalog_sha256':'A'*64},
    {'status':'created_exact_valid','catalog_sha256':'0'*63},
    {'status':'unreviewed','catalog_sha256':'0'*64},
    {'status':'created_exact_valid','catalog_sha256':'0'*64,'extra':True}])
def test_prepared_custody_binding_malformed_fails_before_catalog(bad):
    def forbidden(*a,**k):raise AssertionError('metadata read before fixed binding validation')
    with pytest.raises(RuntimeError,match='prepared_catalog_binding_invalid'):
        index.verify_prepared_catalog(object(),bad,forbidden)


def test_prepared_gap_and_postseal_catalog_drift_refuse():
    observed={'catalog':'original'}
    def reader(*a,**k):return deepcopy(observed),rail._json_sha256(observed)
    prepared={'status':'created_exact_valid','catalog_sha256':rail._json_sha256(observed)}
    assert index.verify_prepared_catalog(object(),prepared,reader)
    for label in ('gap_before_receipt','change_after_readback_or_checkpoint'):
        observed['catalog']=label
        with pytest.raises(RuntimeError,match='prepared_catalog_drift'):
            index.verify_prepared_catalog(object(),prepared,reader)


@pytest.mark.parametrize('position, replacement',[
    (5,True),(6,True),(9,'hash'),(10,3),(11,5),(12,'expression'),(13,'predicate'),
    (14,'0 0 0 1'),(15,['case_id','occurred_at','generation','event_id']),
    (16,['pg_catalog.text_ops']*4),(17,['pg_catalog.C',None,None,'pg_catalog.default']),
])
def test_new_index_qualified_vector_and_shape_drift_held(monkeypatch,position,replacement):
    row=list(index._expected_index(index.EXPECTED_DEFINITION,
        ('case_id','generation','occurred_at','event_id'),
        ('pg_catalog.text_ops','pg_catalog.int8_ops','pg_catalog.timestamptz_ops','pg_catalog.text_ops'),
        ('pg_catalog.default',None,None,'pg_catalog.default')))
    row[position]=replacement
    monkeypatch.setattr(index,'_index_state',lambda *a:tuple(row))
    with pytest.raises(RuntimeError,match='definition_or_state_mismatch'):index.verify_index(object())


def test_local_prepared_lock_uses_stricter_caps_and_fixed_DML_compatible_mode(monkeypatch):
    db=SettingsDB({'statement_timeout':700,'lock_timeout':20})
    db.info=SimpleNamespace(transaction_status=TransactionStatus.INTRANS)
    execute=db.execute
    def fixed(sql,params=()):
        if sql=='lock table app_private.oom_manager_case_events in share update exclusive mode':
            db.sql.append((sql,params));return SimpleNamespace()
        return execute(sql,params)
    db.execute=fixed
    reader=lambda *a,**k:({'synthetic':'canonical'},'0'*64)
    assert index.lock_prepared_catalog(db,{'status':'created_exact_valid','catalog_sha256':'0'*64},reader)
    configs=[(q,p) for q,p in db.sql if 'set_config' in q]
    assert configs==[('select pg_catalog.set_config(%s,%s,true)',('statement_timeout','700')),
        ('select pg_catalog.set_config(%s,%s,true)',('lock_timeout','20'))]
    assert sum('lock table' in q for q,p in db.sql)==1


def test_metadata_caps_are_acknowledged_before_read_and_restored_on_early_failure(monkeypatch):
    db=SettingsDB({'statement_timeout':0,'lock_timeout':0})
    observed=[]
    def fail(db,required=True):
        observed.append(dict(db.settings))
        raise RuntimeError('synthetic_metadata_failure')
    monkeypatch.setattr(index,'verify_index',fail)
    with pytest.raises(RuntimeError,match='synthetic_metadata_failure'):index.prepare_index(db,None)
    assert observed==[{'statement_timeout':3000,'lock_timeout':1000}]
    assert db.settings==db.original and not db.build_settings


def test_existing_path_also_restores_and_postbuild_metadata_caps_are_stricter(monkeypatch):
    db=SettingsDB({'statement_timeout':0,'lock_timeout':0})
    observations=[]
    def verify(db,required=True):
        observations.append(('index',dict(db.settings)))
        return db.built
    monkeypatch.setattr(index,'verify_index',verify)
    monkeypatch.setattr(index,'verify_target',lambda db:observations.append(('target',dict(db.settings))) or True)
    row=['app_private','oom_manager_case_events',index.INDEX_NAME,False,False,True,True,index.EXPECTED_DEFINITION]
    def reader(db,**scope):
        observations.append(('catalog',dict(db.settings)))
        value={'indexes':[row] if db.built else []}
        return value,rail._json_sha256(value)
    first=index.prepare_index(db,reader)
    assert first['status']=='created_exact_valid'
    assert db.build_settings==[{'statement_timeout':180000,'lock_timeout':1000}]
    assert all(settings=={'statement_timeout':3000,'lock_timeout':1000} for _,settings in observations)
    assert db.settings==db.original
    observations.clear()
    assert index.prepare_index(db,reader)['status']=='existing_exact_valid'
    assert all(settings=={'statement_timeout':3000,'lock_timeout':1000} for _,settings in observations)
    assert db.settings==db.original and len(db.build_settings)==1
