"""One fixed additive Manager index contract; no CLI, repair or target input.

Concurrent preparation belongs exclusively to the strict ordinal-27 rail.
Per-statement caps do not provide the separately required owned five-minute
invocation/cleanup deadline. No automatic retry or DROP is performed.
"""
import re
from psycopg.pq import TransactionStatus

MIGRATION_ID = "202612300001_oom_manager_event_generation_index"
FILENAME = MIGRATION_ID + ".sql"
DESCRIPTION = "Add the Manager case-generation event lookup index without changing retained history."
PRIOR_PREFIX_SHA256 = "ea8f44aa783692b8b4e24222cbb22a88d5b90aa723867a34391f587d0daae042"
SQL_SHA256 = "0d0f70fa971e39509f4b1449f34abbd579b18ab6cf0a9e28d1f1e3051b614f33"
TABLE_NAME = "app_private.oom_manager_case_events"
FUNCTION_NAME = "app_private.reject_oom_manager_case_event_mutation"
INDEX_NAME = "oom_manager_case_events_generation_idx"
EXPECTED_DEFINITION = "CREATE INDEX oom_manager_case_events_generation_idx ON app_private.oom_manager_case_events USING btree (case_id, generation, occurred_at, event_id)"
CREATE_SQL = "CREATE INDEX CONCURRENTLY oom_manager_case_events_generation_idx ON app_private.oom_manager_case_events USING btree (case_id, generation, occurred_at, event_id)"
OLD_INDEXES = (
    ("oom_manager_case_events_case_idx", "CREATE INDEX oom_manager_case_events_case_idx ON app_private.oom_manager_case_events USING btree (case_id, occurred_at, event_id)"),
    ("oom_manager_case_events_pkey", "CREATE UNIQUE INDEX oom_manager_case_events_pkey ON app_private.oom_manager_case_events USING btree (event_id)"),
)
ERROR = "oom_manager_generation_index"


def _index_state(connection, name):
    return connection.execute("""select c.relkind,pg_catalog.pg_get_indexdef(i.indexrelid),
        i.indisvalid,i.indisready,i.indislive,i.indisunique,i.indisprimary,i.indisexclusion,
        i.indisreplident,am.amname,i.indnkeyatts,i.indnatts,
        pg_catalog.pg_get_expr(i.indexprs,i.indrelid),pg_catalog.pg_get_expr(i.indpred,i.indrelid),
        i.indoption::text,
        array(select a.attname from unnest(i.indkey::smallint[]) with ordinality k(num,ord)
            left join pg_catalog.pg_attribute a on a.attrelid=i.indrelid and a.attnum=k.num order by k.ord),
        array(select ns.nspname||'.'||op.opcname from unnest(i.indclass::oid[]) with ordinality k(num,ord)
            join pg_catalog.pg_opclass op on op.oid=k.num
            join pg_catalog.pg_namespace ns on ns.oid=op.opcnamespace order by k.ord),
        array(select case when k.num=0 then null else ns.nspname||'.'||co.collname end
            from unnest(i.indcollation::oid[]) with ordinality k(num,ord)
            left join pg_catalog.pg_collation co on co.oid=k.num
            left join pg_catalog.pg_namespace ns on ns.oid=co.collnamespace order by k.ord),
        c.relpersistence,c.reloptions,c.reltablespace,
        tn.nspname,t.relname,i.indimmediate,i.indnullsnotdistinct,c.relowner=t.relowner
        from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
        left join pg_catalog.pg_index i on i.indexrelid=c.oid
        left join pg_catalog.pg_am am on am.oid=c.relam
        left join pg_catalog.pg_class t on t.oid=i.indrelid
        left join pg_catalog.pg_namespace tn on tn.oid=t.relnamespace
        where n.nspname='app_private' and c.relname=%s""", (name,)).fetchone()


def _expected_index(definition, keys, opclasses, collations, *, primary=False):
    return ('i',definition,True,True,True,primary,primary,False,False,'btree',len(keys),len(keys),
        None,None,' '.join('0' for _ in keys),list(keys),list(opclasses),list(collations),'p',None,0,
        'app_private','oom_manager_case_events',True,False,True)


def verify_index(connection, *, required=True):
    row = _index_state(connection, INDEX_NAME)
    if row is None:
        if required:
            raise RuntimeError(ERROR + "_missing")
        return False
    wanted = _expected_index(EXPECTED_DEFINITION,
        ('case_id','generation','occurred_at','event_id'),
        ('pg_catalog.text_ops','pg_catalog.int8_ops','pg_catalog.timestamptz_ops','pg_catalog.text_ops'),
        ('pg_catalog.default',None,None,'pg_catalog.default'))
    if tuple(row) != wanted:
        raise RuntimeError(ERROR + "_definition_or_state_mismatch")
    return True


def verify_target(connection):
    """Exact public-DDL contract, using qualified identities rather than OIDs."""
    row = connection.execute("""select c.relkind,c.relrowsecurity,c.relforcerowsecurity,
        c.relowner=(select oid from pg_catalog.pg_roles where rolname=current_user),
        c.relpersistence,c.relispartition,am.amname,c.reloptions
        from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
        left join pg_catalog.pg_am am on am.oid=c.relam
        where n.nspname='app_private' and c.relname='oom_manager_case_events'""").fetchone()
    if row is None or tuple(row) != ('r',False,False,True,'p',False,'heap',None):
        raise RuntimeError(ERROR + "_ordinary_owned_table_required")
    columns = connection.execute("""select a.attnum,a.attname,
        pg_catalog.format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attisdropped,
        case when a.attcollation=0 then null else n.nspname||'.'||c.collname end,
        pg_catalog.pg_get_expr(d.adbin,d.adrelid),a.attidentity,a.attgenerated,a.attinhcount,a.attislocal
        from pg_catalog.pg_attribute a left join pg_catalog.pg_collation c on c.oid=a.attcollation
        left join pg_catalog.pg_namespace n on n.oid=c.collnamespace
        left join pg_catalog.pg_attrdef d on d.adrelid=a.attrelid and d.adnum=a.attnum
        where a.attrelid='app_private.oom_manager_case_events'::regclass and a.attnum>0 order by a.attnum""").fetchall()
    wanted=[]
    for num,name,kind,collation,default in (
        (1,'event_id','text','pg_catalog.default',None),
        (2,'case_id','text','pg_catalog.default',None),
        (3,'generation','bigint',None,None),
        (4,'event_type','text','pg_catalog.default',None),
        (5,'event_payload','jsonb',None,None),
        (6,'occurred_at','timestamp with time zone',None,'now()')):
        wanted.append((num,name,kind,True,False,collation,default,'','',0,True))
    if [tuple(r) for r in columns] != wanted:
        raise RuntimeError(ERROR + "_exact_columns_required")
    constraints=connection.execute("""select c.conname,c.contype,c.condeferrable,c.condeferred,
        c.convalidated,pg_catalog.pg_get_constraintdef(c.oid),
        array(select a.attname from unnest(c.conkey) with ordinality k(num,ord)
            join pg_catalog.pg_attribute a on a.attrelid=c.conrelid and a.attnum=k.num order by k.ord),
        n.nspname,t.relname,
        array(select a.attname from unnest(c.confkey) with ordinality k(num,ord)
            join pg_catalog.pg_attribute a on a.attrelid=c.confrelid and a.attnum=k.num order by k.ord),
        case when c.contype='f' then c.confmatchtype end,
        case when c.contype='f' then c.confupdtype end,
        case when c.contype='f' then c.confdeltype end,c.conparentid=0
        from pg_catalog.pg_constraint c left join pg_catalog.pg_class t on t.oid=c.confrelid
        left join pg_catalog.pg_namespace n on n.oid=t.relnamespace
        where c.conrelid='app_private.oom_manager_case_events'::regclass order by c.conname""").fetchall()
    common=(False,False,True)
    check_type="CHECK ((event_type = ANY (ARRAY['created'::text, 'evidence_changed'::text, 'claimed'::text, 'heartbeat'::text, 'delegated'::text, 'reassessment_scheduled'::text, 'delivery_confirmed'::text, 'delivery_suppressed'::text, 'completed'::text, 'contained'::text, 'exception'::text])))"
    expected=[
        ('oom_manager_case_events_case_id_fkey','f',*common,
         'FOREIGN KEY (case_id) REFERENCES app_private.oom_manager_cases(case_id)',
         ['case_id'],'app_private','oom_manager_cases',['case_id'],'s','a','a',True),
        ('oom_manager_case_events_event_type_check','c',*common,check_type,
         ['event_type'],None,None,[],None,None,None,True),
        ('oom_manager_case_events_generation_check','c',*common,'CHECK ((generation > 0))',
         ['generation'],None,None,[],None,None,None,True),
        ('oom_manager_case_events_pkey','p',*common,'PRIMARY KEY (event_id)',
         ['event_id'],None,None,[],None,None,None,True),
    ]
    if [tuple(r) for r in constraints] != expected:
        raise RuntimeError(ERROR + "_exact_constraints_required")
    for (name,definition),keys,ops,collations,primary in (
        (OLD_INDEXES[0],('case_id','occurred_at','event_id'),
         ('pg_catalog.text_ops','pg_catalog.timestamptz_ops','pg_catalog.text_ops'),
         ('pg_catalog.default',None,'pg_catalog.default'),False),
        (OLD_INDEXES[1],('event_id',),('pg_catalog.text_ops',),('pg_catalog.default',),True)):
        if tuple(_index_state(connection,name) or ()) != _expected_index(definition,keys,ops,collations,primary=primary):
            raise RuntimeError(ERROR + "_original_index_catalog_required")
    names=connection.execute("""select c.relname from pg_catalog.pg_index i join pg_catalog.pg_class c on c.oid=i.indexrelid
        where i.indrelid='app_private.oom_manager_case_events'::regclass order by c.relname""").fetchall()
    old=[(name,) for name,_ in OLD_INDEXES]
    if [tuple(r) for r in names] not in (old,sorted(old+[(INDEX_NAME,)])):
        raise RuntimeError(ERROR + "_original_index_catalog_required")
    trigger=connection.execute("""select t.tgenabled,t.tgtype,n.nspname,p.proname,
        pg_catalog.pg_get_function_identity_arguments(p.oid),p.prosrc,p.prosecdef,l.lanname,
        p.proconfig,p.proleakproof,p.provolatile,p.proparallel,p.proisstrict,p.proretset,p.prokind,
        p.pronargdefaults,p.proowner=(select oid from pg_catalog.pg_roles where rolname=current_user),
        tn.nspname,ty.typname
        from pg_catalog.pg_trigger t join pg_catalog.pg_proc p on p.oid=t.tgfoid
        join pg_catalog.pg_namespace n on n.oid=p.pronamespace
        join pg_catalog.pg_language l on l.oid=p.prolang
        join pg_catalog.pg_type ty on ty.oid=p.prorettype
        join pg_catalog.pg_namespace tn on tn.oid=ty.typnamespace
        where t.tgrelid='app_private.oom_manager_case_events'::regclass and not t.tgisinternal order by t.tgname""").fetchall()
    body="\nbegin\n  raise exception 'oom_manager_case_events_append_only';\nend;\n"
    if [tuple(r) for r in trigger] != [('O',27,'app_private','reject_oom_manager_case_event_mutation','',
        body,False,'plpgsql',None,False,'v','u',False,False,'f',0,True,'pg_catalog','trigger')]:
        raise RuntimeError(ERROR + "_append_only_guard_required")
    return True


def _prepared(status, digest):
    return {'status':status,'catalog_sha256':digest}


def verify_prepared_catalog(connection, prepared, catalog_reader):
    if (not isinstance(prepared,dict) or set(prepared)!={'status','catalog_sha256'}
            or prepared['status'] not in ('existing_exact_valid','created_exact_valid')
            or not isinstance(prepared['catalog_sha256'],str)
            or not re.fullmatch('[0-9a-f]{64}',prepared['catalog_sha256'])):
        raise RuntimeError(ERROR + '_prepared_catalog_binding_invalid')
    if catalog_reader(connection,relations=[TABLE_NAME],functions=[FUNCTION_NAME])[1] != prepared['catalog_sha256']:
        raise RuntimeError(ERROR + '_prepared_catalog_drift')
    return True


def lock_prepared_catalog(connection, prepared, catalog_reader):
    if connection.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError(ERROR + '_receipt_transaction_required')
    settings=dict(connection.execute("select name,setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())
    limits={'statement_timeout':180000,'lock_timeout':1000}
    for name,cap in limits.items():
        value=min(settings[name],cap) if settings[name] else cap
        connection.execute('select pg_catalog.set_config(%s,%s,true)',(name,str(value)))
    actual=dict(connection.execute("select name,setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())
    expected={name:min(settings[name],cap) if settings[name] else cap for name,cap in limits.items()}
    if actual!=expected:
        raise RuntimeError(ERROR + '_local_timeout_not_acknowledged')
    # Permits row-level DML; not a lock on arbitrary function/ACL changes.
    connection.execute('lock table app_private.oom_manager_case_events in share update exclusive mode')
    return verify_prepared_catalog(connection,prepared,catalog_reader)


def prepare_index(connection, catalog_reader):
    """Bound new metadata/build phases; always restore the original session caps.

    The initial settings read and in-process work still require the separately
    owned whole-invocation deadline. No caller transaction is committed here.
    """
    if not connection.autocommit or connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError(ERROR + "_requires_idle_autocommit")
    settings = dict(connection.execute("select name,setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())
    metadata = {'statement_timeout':3000,'lock_timeout':1000}
    build = {'statement_timeout':180000,'lock_timeout':1000}
    def configure(limits):
        bounded = {name:min(settings[name],cap) if settings[name] else cap for name,cap in limits.items()}
        for name, milliseconds in bounded.items():
            connection.execute("select pg_catalog.set_config(%s,%s,false)",(name,str(milliseconds)))
        actual = dict(connection.execute("select name,setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())
        if actual != bounded:
            raise RuntimeError(ERROR + "_timeout_not_acknowledged")
    try:
        configure(metadata)
        present = verify_index(connection, required=False)
        verify_target(connection)
        before, before_sha = catalog_reader(connection, relations=[TABLE_NAME], functions=[FUNCTION_NAME])
        if present:
            return _prepared("existing_exact_valid", before_sha)
        configure(build)
        connection.execute(CREATE_SQL)
        configure(metadata)
        verify_index(connection)
        verify_target(connection)
        after, after_sha = catalog_reader(connection, relations=[TABLE_NAME], functions=[FUNCTION_NAME])
        expected = {**before, 'indexes':sorted(before['indexes'] + [[
            'app_private','oom_manager_case_events',INDEX_NAME,False,False,True,True,EXPECTED_DEFINITION]])}
        if after != expected:
            raise RuntimeError(ERROR + "_unrelated_catalog_changed")
        return _prepared("created_exact_valid", after_sha)
    finally:
        for name, milliseconds in settings.items():
            connection.execute("select pg_catalog.set_config(%s,%s,false)",(name,str(milliseconds)))
        if dict(connection.execute("select name,setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall()) != settings:
            raise RuntimeError(ERROR + "_timeout_restore_failed")
