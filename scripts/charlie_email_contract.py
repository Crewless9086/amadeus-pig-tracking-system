"""Closed future Gmail24 catalogue/preservation contract; no apply CLI or selectable SQL."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

MIGRATION_ID = "20261206112436_charlie_gmail_readonly_admin"
FILENAME = MIGRATION_ID + ".sql"
DESCRIPTION = "Add private Gmail readonly connector custody and source-linked Admin intake metadata."
SQL_SHA256 = "0f5f24ac9d790911c724ed7f988cfee364ac768836e4d9e2ed562d0f44a2c3ac"
EXPECTED_SHA256 = "ad697d4484823068fd92d46e6e4ef96d316ebdbdc5e9893f8a972ba27e60fffd"
PRIOR_PREFIX_SHA256 = "6fd217bdf9d66db2eaa8a47b4c26a3b6ec65a9f41f9c7e5a029c3565cbb81fac"
NEW_RELATIONS = ("app_private.charlie_gmail_connections", "app_private.charlie_gmail_oauth_states", "public.charlie_email_sources")
PRIVATE_RAILS = tuple("public." + name for name in (
    "charlie_owner_bindings", "charlie_conversation_threads", "charlie_conversation_messages",
    "charlie_owner_intents", "charlie_tool_executions", "charlie_notification_outbox"))
# Bindings/messages already belong to the historical prefix22 catalogue.
RELATIONS = NEW_RELATIONS + tuple(name for name in PRIVATE_RAILS if name not in (
    "public.charlie_owner_bindings", "public.charlie_conversation_messages"))
ACCESS_RELATIONS = NEW_RELATIONS + PRIVATE_RAILS
PARENTS = ("public.charlie_admin_work_items",) + PRIVATE_RAILS
PARENT_KEYS = ("work_item_id", "binding_id", "thread_id", "message_id", "intent_id", "execution_id", "outbox_id")
PUBLIC_ROLES = {"PUBLIC", "anon", "authenticated"}
STRUCTURE_KEYS = ("relations", "columns", "constraints", "foreign_keys", "indexes", "triggers",
                  "internal_triggers", "rules", "views", "functions", "function_acl", "policies")
EXPECTED_PATH = Path(__file__).with_name("charlie_email_catalog.json")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def normalized_structure(manifest):
    result = {key: deepcopy(manifest[key]) for key in STRUCTURE_KEYS}
    seen = set()
    for row in result["internal_triggers"]:
        if len(row) != 20 or not re.fullmatch(r"RI_ConstraintTrigger_[ac]_[1-9][0-9]{0,9}", row[2]):
            raise RuntimeError("gmail23_generated_trigger_identity_invalid")
        oid = int(row[2].rsplit("_", 1)[1])
        kind = "c" if row[:2] == row[12:14] else "a"
        prefix = 'CREATE CONSTRAINT TRIGGER "' + row[2] + '" '
        if oid > 4294967295 or oid in seen or not row[5].startswith(prefix) or not row[2].startswith("RI_ConstraintTrigger_" + kind + "_"):
            raise RuntimeError("gmail23_generated_trigger_definition_invalid")
        seen.add(oid)
        row[2], row[5] = "<generated>", 'CREATE CONSTRAINT TRIGGER "<generated>" ' + row[5][len(prefix):]
    result["internal_triggers"].sort(key=canonical)
    return result


def expected_structure(function_contract=None):
    data = EXPECTED_PATH.read_bytes()
    if sha256(data).hexdigest() != EXPECTED_SHA256:
        raise RuntimeError("gmail23_expected_catalogue_source_changed")
    expected = json.loads(data)
    if function_contract is not None:
        # Builtin function custody belongs to this database, not the fixture's
        # creator. Callers supply the validated, captured pg_catalog contract;
        # every other trigger field remains the exact pinned fixture value.
        for row in expected["internal_triggers"]:
            function = function_contract[row[17]]
            row[18], row[19] = function["arguments"], function["owner"]
    return expected


def security_custody(connection):
    direct = connection.execute("""select n.nspname,c.relname,'table',NULL::text,
        coalesce(gr.rolname,'PUBLIC'),pg_get_userbyid(x.grantor),x.privilege_type,x.is_grantable
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        cross join lateral aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) x
        left join pg_roles gr on gr.oid=x.grantee where (n.nspname||'.'||c.relname)=any(%s)
        union all select n.nspname,c.relname,'column',a.attname,
        coalesce(gr.rolname,'PUBLIC'),pg_get_userbyid(x.grantor),x.privilege_type,x.is_grantable
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        join pg_attribute a on a.attrelid=c.oid and a.attnum>0 and not a.attisdropped
        cross join lateral aclexplode(a.attacl) x left join pg_roles gr on gr.oid=x.grantee
        where (n.nspname||'.'||c.relname)=any(%s) order by 1,2,3,4,5,6,7,8""", (list(ACCESS_RELATIONS), list(ACCESS_RELATIONS))).fetchall()
    roles = {"anon", "authenticated", "service_role", "postgres", "charlie_admission_reader"}
    for row in direct:
        roles.update(row[4:6])
    members = connection.execute("""select r.rolname,m.rolname,g.rolname,a.admin_option,a.inherit_option,a.set_option
        from pg_auth_members a join pg_roles r on r.oid=a.roleid join pg_roles m on m.oid=a.member
        join pg_roles g on g.oid=a.grantor order by 1,2,3""").fetchall()
    while True:
        expanded = set(roles)
        for row in members:
            if roles.intersection(row[:2]):
                expanded.update(row[:3])
        if expanded == roles:
            break
        roles = expanded
    state = connection.execute("""select rolname,rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,rolreplication,rolbypassrls
        from pg_roles where rolname=any(%s) order by rolname""", (sorted(roles),)).fetchall()
    defaults = connection.execute("""select pg_get_userbyid(d.defaclrole),coalesce(n.nspname,''),d.defaclobjtype,
        coalesce(r.rolname,'PUBLIC'),pg_get_userbyid(x.grantor),x.privilege_type,x.is_grantable
        from pg_default_acl d left join pg_namespace n on n.oid=d.defaclnamespace
        cross join lateral aclexplode(d.defaclacl) x left join pg_roles r on r.oid=x.grantee
        where d.defaclnamespace=0 or n.nspname in ('public','app_private') order by 1,2,3,4,5,6,7""").fetchall()
    return json.loads(canonical({"version": 1, "direct_acl": direct, "roles": state,
        "membership": [row for row in members if roles.intersection(row[:2])], "default_acls": defaults}))


def _effective_access(connection):
    table_access, column_access, backend_missing = connection.execute("""with relations as (
        select unnest(%s::text[]) as name), clients as (select unnest(array['anon','authenticated']) as role)
        select exists(select 1 from relations t cross join clients r cross join
            unnest(array['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) p(name)
            where has_table_privilege(r.role,t.name,p.name)),
        exists(select 1 from relations t cross join clients r
            where has_any_column_privilege(r.role,t.name,'SELECT,INSERT,UPDATE,REFERENCES')),
        exists(select 1 from relations t cross join unnest(array['SELECT','INSERT','UPDATE','DELETE']) p(name)
            where not has_table_privilege(current_user,t.name,p.name))""", (list(ACCESS_RELATIONS),)).fetchone()
    if table_access or column_access or backend_missing:
        raise RuntimeError("gmail23_effective_access_contract_failed")


def _parent_history(connection):
    from psycopg import sql
    result = {}
    for table, key in zip(PARENTS, PARENT_KEYS, strict=True):
        digest, count = sha256(), 0
        schema, name = table.split(".")
        query = sql.SQL('''select {key},octet_length(convert_to(to_jsonb(t)::text,'UTF8')),
            sha256(convert_to(to_jsonb(t)::text,'UTF8')) from only {table} t order by {key} collate "C"''').format(
                key=sql.Identifier(key), table=sql.Identifier(schema, name))
        with connection.cursor(name="gmail23_" + key) as cursor:
            cursor.execute(query)
            while rows := cursor.fetchmany(500):
                for identity, length, row_hash in rows:
                    encoded = identity.encode("utf-8")
                    digest.update(len(encoded).to_bytes(8, "big"))
                    digest.update(encoded)
                    digest.update(length.to_bytes(8, "big"))
                    digest.update(bytes(row_hash))
                    count += 1
        result[table] = {"algorithm": "complete_row_sha256_manifest_v1_c_order", "rows": count, "sha256": digest.hexdigest()}
    return result


def prepare(connection, catalog_reader):
    for relation in NEW_RELATIONS:
        if connection.execute("select to_regclass(%s)", (relation,)).fetchone()[0] is not None:
            raise RuntimeError("gmail23_unreceipted_relation")
    if connection.execute("select exists(select 1 from app_private.migration_log where migration_id=%s)", (MIGRATION_ID,)).fetchone()[0]:
        raise RuntimeError("gmail23_unreceipted_log")
    connection.execute("set local lock_timeout='1s'")
    from psycopg import sql
    connection.execute(sql.SQL("lock table {} in share mode").format(sql.SQL(",").join(
        sql.Identifier(*name.split(".")) for name in PARENTS)))
    from scripts.charlie_admin_ledger_contract import _fk_function_contract
    return {"parents": catalog_reader(connection, relations=list(PARENTS), functions=[])[0],
        "history": _parent_history(connection), "builtins": _fk_function_contract(connection),
        "role_custody": security_custody(connection)}


def verify(connection, catalog_reader, *, before=None):
    from scripts.charlie_admin_ledger_contract import _fk_function_contract
    builtins = _fk_function_contract(connection)
    if before is not None and before["builtins"] != builtins:
        raise RuntimeError("gmail23_parent_history_or_builtins_changed")
    expected = expected_structure(builtins)
    manifest = catalog_reader(connection, relations=list(NEW_RELATIONS), functions=[])[0]
    if normalized_structure(manifest) != expected:
        raise RuntimeError("gmail23_exact_catalogue_required")
    _effective_access(connection)
    custody = security_custody(connection)
    for row in custody["direct_acl"]:
        if ".".join(row[:2]) in NEW_RELATIONS and (row[2] != "table" or row[4] not in ("postgres", "service_role") or row[5] != "postgres" or row[7] is not False):
            raise RuntimeError("gmail23_unreviewed_acl")
    private = catalog_reader(connection, relations=list(PRIVATE_RAILS), functions=[])[0]
    if len(private["relations"]) != len(PRIVATE_RAILS) or any(row[5] is not True for row in private["relations"]):
        raise RuntimeError("gmail23_private_rails_rls_required")
    if connection.execute("select description from app_private.migration_log where migration_id=%s", (MIGRATION_ID,)).fetchall() != [(DESCRIPTION,)]:
        raise RuntimeError("gmail23_exact_log_required")
    if before is not None:
        if before["history"] != _parent_history(connection):
            raise RuntimeError("gmail23_parent_history_or_builtins_changed")
        if any(before["role_custody"][key] != custody[key] for key in ("roles", "membership", "default_acls")):
            raise RuntimeError("gmail23_role_or_default_acl_changed")
        parent = deepcopy(catalog_reader(connection, relations=list(PARENTS), functions=[])[0])
        new_names = {tuple(name.split(".")) for name in NEW_RELATIONS}
        created_triggers = [row for row in parent["internal_triggers"] if tuple(row[12:14]) in new_names]
        if normalized_structure({**manifest, "internal_triggers": created_triggers})["internal_triggers"] != expected["internal_triggers"]:
            raise RuntimeError("gmail23_parent_trigger_delta_changed")
        created_fks = [row for row in parent["foreign_keys"] if tuple(row[2:4]) in new_names]
        if created_fks != manifest["foreign_keys"]:
            raise RuntimeError("gmail23_parent_fk_delta_changed")
        parent["internal_triggers"] = [row for row in parent["internal_triggers"] if row not in created_triggers]
        parent["foreign_keys"] = [row for row in parent["foreign_keys"] if row not in created_fks]
        expected_parent = deepcopy(before["parents"])
        for row in expected_parent["relations"]:
            if ".".join(row[:2]) in PRIVATE_RAILS:
                row[5] = True
        expected_parent["relation_acl"] = [row for row in expected_parent["relation_acl"]
            if not (".".join(row[:2]) in PRIVATE_RAILS and row[2] in PUBLIC_ROLES)]
        expected_parent["column_acl"] = [row for row in expected_parent["column_acl"]
            if not (".".join(row[:2]) in PRIVATE_RAILS and row[3] in PUBLIC_ROLES)]
        expected_acl = [row for row in before["role_custody"]["direct_acl"]
            if not (".".join(row[:2]) in PRIVATE_RAILS and row[4] in PUBLIC_ROLES)]
        actual_old_acl = [row for row in custody["direct_acl"] if ".".join(row[:2]) in PRIVATE_RAILS]
        if actual_old_acl != expected_acl:
            raise RuntimeError("gmail23_nonpublic_or_column_acl_changed")
        if parent != expected_parent:
            raise RuntimeError("gmail23_unrelated_parent_catalogue_changed")
    return {"migration_log_present": True, "email_catalogue_sha256": sha256(canonical(manifest)).hexdigest(),
        "security_custody_sha256": sha256(canonical(custody)).hexdigest(), "public_client_access": False,
        "parent_history_preserved_this_attempt": before is not None}
