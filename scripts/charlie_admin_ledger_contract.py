"""Closed ledger21 catalogue contract. No standalone apply or caller-selected SQL."""
from hashlib import sha256
from copy import deepcopy
import json,re
TABLE='public.charlie_admin_work_items'
MIGRATION_ID='202612040001_create_charlie_admin_work_items'
DESCRIPTION='Add the first CHARLIE Admin release durable private work ledger.'
FILENAME=MIGRATION_ID+'.sql'
RELATIONS=(TABLE,'public.charlie_owner_bindings','public.charlie_conversation_messages')
SQL_SHA256='a75355039a36b60bce5f20b0b76571f0c33f66d227e8f0c2580ba98ed71762cd'

def canonical(value):return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()

def capture(connection):
    row=connection.execute("select c.relkind,c.relrowsecurity,c.relforcerowsecurity,pg_get_userbyid(c.relowner) from pg_class c join pg_namespace n on n.oid=c.relnamespace where n.nspname='public' and c.relname='charlie_admin_work_items'").fetchone()
    if row is None:raise ValueError('ledger_relation_missing')
    relation=dict(zip(('kind','rls','forced_rls','owner'),row))
    columns=connection.execute("""select a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,pg_get_expr(d.adbin,d.adrelid) from pg_attribute a left join pg_attrdef d on d.adrelid=a.attrelid and d.adnum=a.attnum where a.attrelid=to_regclass(%s) and a.attnum>0 and not a.attisdropped order by a.attnum""",(TABLE,)).fetchall()
    constraints=connection.execute("select conname,contype,pg_get_constraintdef(oid,true),convalidated,condeferrable,condeferred from pg_constraint where conrelid=to_regclass(%s) order by conname",(TABLE,)).fetchall()
    indexes=connection.execute("""select c.relname,am.amname,i.indisunique,i.indisvalid,i.indisready,i.indislive,pg_get_indexdef(i.indexrelid) from pg_index i join pg_class c on c.oid=i.indexrelid join pg_am am on am.oid=c.relam where i.indrelid=to_regclass(%s) order by c.relname""",(TABLE,)).fetchall()
    policies=connection.execute("select polname,polcmd,pg_get_expr(polqual,polrelid),pg_get_expr(polwithcheck,polrelid) from pg_policy where polrelid=to_regclass(%s) order by polname",(TABLE,)).fetchall()
    clients=connection.execute("""select r.role,p.privilege,has_table_privilege(r.role,%s,p.privilege) from unnest(array['anon','authenticated']) r(role) cross join unnest(array['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) p(privilege) order by 1,2""",(TABLE,)).fetchall()
    client_columns=connection.execute("""select r.role,a.attname,p.privilege,has_column_privilege(r.role,%s,a.attname,p.privilege) from unnest(array['anon','authenticated']) r(role) cross join pg_attribute a cross join unnest(array['SELECT','INSERT','UPDATE','REFERENCES']) p(privilege) where a.attrelid=to_regclass(%s) and a.attnum>0 and not a.attisdropped order by 1,2,3""",(TABLE,TABLE)).fetchall()
    acls=connection.execute("""select 'table',NULL::text,coalesce(gr.rolname,'PUBLIC'),pg_get_userbyid(x.grantor),x.privilege_type,x.is_grantable from pg_class c cross join lateral aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) x left join pg_roles gr on gr.oid=x.grantee where c.oid=to_regclass(%s)
        union all select 'column',a.attname,coalesce(gr.rolname,'PUBLIC'),pg_get_userbyid(x.grantor),x.privilege_type,x.is_grantable from pg_attribute a cross join lateral aclexplode(a.attacl) x left join pg_roles gr on gr.oid=x.grantee where a.attrelid=to_regclass(%s) and a.attnum>0 and not a.attisdropped order by 1,2,3,4,5,6""",(TABLE,TABLE)).fetchall()
    backend=connection.execute("""select current_user,p.privilege,has_table_privilege(current_user,%s,p.privilege) from unnest(array['SELECT','INSERT','UPDATE','DELETE']) p(privilege) order by 2""",(TABLE,)).fetchall()
    log=connection.execute("select description from app_private.migration_log where migration_id=%s",(MIGRATION_ID,)).fetchall()
    return json.loads(canonical({'relation':relation,'columns':columns,'constraints':constraints,'indexes':indexes,'policies':policies,'public_client_table':clients,'public_client_columns':client_columns,'backend':backend,'direct_acls':acls,'migration_log':log}))

def validate(observed,expected):
    if observed['relation']['kind']!='r' or observed['relation']['rls'] is not True or observed['relation']['forced_rls'] is not False:
        raise ValueError('private_ledger_relation_required')
    if observed['policies'] or any(row[-1] is not False for row in observed['public_client_table']+observed['public_client_columns']):
        raise ValueError('public_client_access_or_policy_remains')
    if any(row[-1] is not True for row in observed['backend']):raise ValueError('backend_ledger_access_missing')
    if observed['migration_log']!=[[DESCRIPTION]]:raise ValueError('exact_ledger_migration_log_required')
    if canonical(observed)!=canonical(expected):raise ValueError('exact_ledger_catalogue_changed')
    return {'catalogue_sha256':sha256(canonical(observed)).hexdigest(),'public_client_access':False,'production_authorized':False}

EXPECTED_STRUCTURE={'relation': {'forced_rls': False, 'kind': 'r', 'owner': 'postgres', 'rls': True}, 'columns': [['work_item_id', 'text', True, None], ['binding_id', 'text', True, None], ['source_message_id', 'text', True, None], ['title', 'text', True, None], ['details', 'text', True, "''::text"], ['status', 'text', True, "'open'::text"], ['assigned_agent', 'text', True, "'charlie'::text"], ['next_action', 'text', True, "''::text"], ['due_at', 'timestamp with time zone', False, None], ['completion_note', 'text', True, "''::text"], ['worker_result', 'jsonb', True, "'{}'::jsonb"], ['evidence', 'jsonb', True, "'{}'::jsonb"], ['worker_run_id', 'text', False, None], ['completed_at', 'timestamp with time zone', False, None], ['created_at', 'timestamp with time zone', True, 'now()'], ['updated_at', 'timestamp with time zone', True, 'now()']], 'constraints': [['charlie_admin_work_items_binding_id_fkey', 'f', 'FOREIGN KEY (binding_id) REFERENCES charlie_owner_bindings(binding_id) ON DELETE CASCADE', True, False, False], ['charlie_admin_work_items_pkey', 'p', 'PRIMARY KEY (work_item_id)', True, False, False], ['charlie_admin_work_items_source_message_id_fkey', 'f', 'FOREIGN KEY (source_message_id) REFERENCES charlie_conversation_messages(message_id) ON DELETE RESTRICT', True, False, False], ['charlie_admin_work_items_source_message_id_key', 'u', 'UNIQUE (source_message_id)', True, False, False], ['charlie_admin_work_items_status_check', 'c', "CHECK (status = ANY (ARRAY['open'::text, 'in_progress'::text, 'waiting_owner'::text, 'waiting_external'::text, 'done'::text, 'cancelled'::text]))", True, False, False], ['charlie_admin_work_items_title_check', 'c', 'CHECK (length(title) >= 1 AND length(title) <= 500)', True, False, False]], 'indexes': [['charlie_admin_work_items_pkey', 'btree', True, True, True, True, 'CREATE UNIQUE INDEX charlie_admin_work_items_pkey ON public.charlie_admin_work_items USING btree (work_item_id)'], ['charlie_admin_work_items_source_message_id_key', 'btree', True, True, True, True, 'CREATE UNIQUE INDEX charlie_admin_work_items_source_message_id_key ON public.charlie_admin_work_items USING btree (source_message_id)'], ['idx_charlie_admin_work_binding_status_updated', 'btree', False, True, True, True, 'CREATE INDEX idx_charlie_admin_work_binding_status_updated ON public.charlie_admin_work_items USING btree (binding_id, status, updated_at DESC)'], ['idx_charlie_admin_work_due', 'btree', False, True, True, True, "CREATE INDEX idx_charlie_admin_work_due ON public.charlie_admin_work_items USING btree (due_at) WHERE ((due_at IS NOT NULL) AND (status = ANY (ARRAY['open'::text, 'in_progress'::text, 'waiting_owner'::text, 'waiting_external'::text])))"]], 'policies': [], 'migration_log': [['Add the first CHARLIE Admin release durable private work ledger.']]}

def security_custody(connection):
 observed=capture(connection);direct=observed['direct_acls']
 roles={'anon','authenticated','service_role',observed['relation']['owner']}
 for row in direct:roles.update(row[2:4])
 state=connection.execute("select rolname,rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,rolreplication,rolbypassrls from pg_roles order by rolname").fetchall()
 members=connection.execute("select r.rolname,m.rolname,g.rolname,a.admin_option,a.inherit_option,a.set_option from pg_auth_members a join pg_roles r on r.oid=a.roleid join pg_roles m on m.oid=a.member join pg_roles g on g.oid=a.grantor order by 1,2,3").fetchall()
 while True:
  expanded=set(roles)
  for row in members:
   if roles.intersection(row[:2]):expanded.update(row[:3])
  if expanded==roles:break
  roles=expanded
 return json.loads(canonical({'version':1,'direct_acl':direct,'roles':[row for row in state if row[0] in roles],'membership':[row for row in members if roles.intersection(row[:2])]}))

FK_FUNCTIONS=('RI_FKey_check_ins','RI_FKey_check_upd','RI_FKey_cascade_del','RI_FKey_noaction_upd','RI_FKey_restrict_del')
def _fk_function_contract(connection):
 rows=connection.execute("select p.proname,pg_get_function_identity_arguments(p.oid),pg_get_userbyid(p.proowner),l.lanname,format_type(p.prorettype,null),p.proretset,p.prosecdef,p.proleakproof,p.provolatile,p.proparallel,p.prosrc from pg_proc p join pg_namespace n on n.oid=p.pronamespace join pg_language l on l.oid=p.prolang where n.nspname='pg_catalog' and p.proname=any(%s) order by p.proname",(list(FK_FUNCTIONS),)).fetchall()
 if len(rows)!=5 or {row[0] for row in rows}!=set(FK_FUNCTIONS):raise RuntimeError('charlie_ledger_builtin_contract_missing')
 for row in rows:
  if row[1]!='' or not row[2] or tuple(row[3:10])!=('internal','trigger',False,False,False,'v','s') or row[10]!=row[0]:raise RuntimeError('charlie_ledger_builtin_contract_changed')
 return {row[0]:{'arguments':row[1],'owner':row[2]} for row in rows}

def _validate_created_fk_triggers(connection,rows,function_contract):
 visibility=dict(connection.execute("select name,pg_table_is_visible(to_regclass(name)) from unnest(%s::text[]) t(name)",(list(RELATIONS),)).fetchall())
 expected={('charlie_admin_work_items_binding_id_fkey','charlie_owner_bindings'):(('charlie_admin_work_items','RI_FKey_check_ins',5,'INSERT'),('charlie_admin_work_items','RI_FKey_check_upd',17,'UPDATE'),('charlie_owner_bindings','RI_FKey_cascade_del',9,'DELETE'),('charlie_owner_bindings','RI_FKey_noaction_upd',17,'UPDATE')),('charlie_admin_work_items_source_message_id_fkey','charlie_conversation_messages'):(('charlie_admin_work_items','RI_FKey_check_ins',5,'INSERT'),('charlie_admin_work_items','RI_FKey_check_upd',17,'UPDATE'),('charlie_conversation_messages','RI_FKey_restrict_del',9,'DELETE'),('charlie_conversation_messages','RI_FKey_noaction_upd',17,'UPDATE'))}
 wanted=[]
 for (constraint,target),specs in expected.items():
  for table,fn,kind,operation in specs:
   other=target if table=='charlie_admin_work_items' else 'charlie_admin_work_items'
   reference=other if visibility['public.'+other] is True else 'public.'+other
   definition='CREATE CONSTRAINT TRIGGER "<generated>" AFTER '+operation+' ON public.'+table+' FROM '+reference+' NOT DEFERRABLE INITIALLY IMMEDIATE FOR EACH ROW EXECUTE FUNCTION "'+fn+'"()'
   wanted.append(['public',table,'<generated>','O',kind,definition,'public',constraint,'f',False,False,True,'public','charlie_admin_work_items','public',target,'pg_catalog',fn,function_contract[fn]['arguments'],function_contract[fn]['owner']])
 normalized=[];generated_oids=set()
 for row in rows:
  if len(row)!=20:raise RuntimeError('charlie_ledger_full_trigger_row_required')
  value=list(row);suffix='c' if row[1]=='charlie_admin_work_items' else 'a'
  if not re.fullmatch('RI_ConstraintTrigger_'+suffix+'_[1-9][0-9]{0,9}',row[2]):raise RuntimeError('charlie_ledger_generated_trigger_identity_invalid')
  oid=int(row[2].rsplit('_',1)[1])
  if oid>4294967295 or oid in generated_oids:raise RuntimeError('charlie_ledger_generated_trigger_oid_invalid')
  generated_oids.add(oid)
  prefix='CREATE CONSTRAINT TRIGGER "'+row[2]+'" '
  if not row[5].startswith(prefix):raise RuntimeError('charlie_ledger_trigger_definition_identity_changed')
  value[2]='<generated>';value[5]='CREATE CONSTRAINT TRIGGER "<generated>" '+row[5][len(prefix):]
  normalized.append(value)
 if sorted(map(canonical,normalized))!=sorted(map(canonical,wanted)):raise RuntimeError('charlie_ledger_complete_fk_trigger_contract_changed')

def prepare(connection,catalog_reader):
 if connection.execute('select to_regclass(%s)',(TABLE,)).fetchone()[0] is not None:raise RuntimeError('charlie_ledger_unreceipted_relation')
 if connection.execute('select exists(select 1 from app_private.migration_log where migration_id=%s)',(MIGRATION_ID,)).fetchone()[0]:raise RuntimeError('charlie_ledger_unreceipted_log')
 for relation,column in ((RELATIONS[1],'binding_id'),(RELATIONS[2],'message_id')):
  if connection.execute("select count(*) from pg_attribute where attrelid=to_regclass(%s) and attname=%s and atttypid='text'::regtype and attnotnull and not attisdropped",(relation,column)).fetchone()[0]!=1:raise RuntimeError('charlie_ledger_canonical_prerequisite_missing')
 return {'prerequisite_catalog':catalog_reader(connection,relations=list(RELATIONS[1:]),functions=[])[0],'fk_function_contract':_fk_function_contract(connection)}

def verify(connection,catalog_reader,*,before=None):
 observed=capture(connection)
 if canonical({k:observed[k] for k in EXPECTED_STRUCTURE})!=canonical(EXPECTED_STRUCTURE):raise RuntimeError('charlie_ledger_exact_schema_required')
 if any(row[-1] is not False for row in observed['public_client_table']+observed['public_client_columns']):raise RuntimeError('charlie_ledger_public_access_remains')
 if any(row[-1] is not True for row in observed['backend']):raise RuntimeError('charlie_ledger_backend_access_missing')
 owner=observed['relation']['owner']
 for row in observed['direct_acls']:
  if row[0]!='table' or row[2] not in (owner,'service_role') or row[3]!=owner or row[5] is not False:raise RuntimeError('charlie_ledger_unreviewed_default_or_column_acl')
 if before is not None:
  after_prerequisites=catalog_reader(connection,relations=list(RELATIONS[1:]),functions=[])[0]
  preserved=deepcopy(after_prerequisites)
  created=[row for row in preserved['internal_triggers'] if row[12:14]==['public','charlie_admin_work_items']]
  if _fk_function_contract(connection)!=before['fk_function_contract']:raise RuntimeError('charlie_ledger_builtin_changed_during_migration')
  _validate_created_fk_triggers(connection,created,before['fk_function_contract'])
  preserved['internal_triggers']=[row for row in preserved['internal_triggers'] if row not in created]
  new_fks=[row for row in preserved['foreign_keys'] if row[2:4]==['public','charlie_admin_work_items']]
  if len(new_fks)!=2 or {(row[1],row[5],row[11]) for row in new_fks}!={('charlie_admin_work_items_binding_id_fkey','charlie_owner_bindings','c'),('charlie_admin_work_items_source_message_id_fkey','charlie_conversation_messages','r')} or any(row[0]!='public' or row[4]!='public' or row[6] or row[7] or row[8] is not True or row[9]!='s' or row[10]!='a' for row in new_fks):raise RuntimeError('charlie_ledger_exact_fk_delta_required')
  preserved['foreign_keys']=[row for row in preserved['foreign_keys'] if row not in new_fks]
  if before['prerequisite_catalog']!=preserved:raise RuntimeError('charlie_ledger_prerequisite_catalog_changed')
 return {'migration_log_present':True,'ledger_schema_sha256':sha256(canonical(observed)).hexdigest(),'security_custody_sha256':sha256(canonical(security_custody(connection))).hexdigest(),'public_client_access':False,'prerequisite_catalog_preserved_this_attempt':before is not None}
