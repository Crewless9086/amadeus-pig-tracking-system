"""Exact PR1500 custody and readback; callable only from the closed migration rail."""
from __future__ import annotations

import hashlib
import json
import uuid

MIGRATION_ID = "202612040002_revoke_public_charlie_mission_access"
FILENAME = MIGRATION_ID + ".sql"
SHA256 = "94f4d4b4559005462a636e8d724d0e965fa84bb6cba2dd3ce1bad7e121a51b21"
DESCRIPTION = "Revoke public-client table privileges from CHARLIE mission authority and history while preserving backend and admission-reader access."
RELATIONS = ("public.charlie_missions", "public.charlie_mission_events")
PUBLIC_CLIENTS = ("anon", "authenticated")
BACKENDS = {"service_role": ("SELECT", "INSERT", "UPDATE", "DELETE"),
            "charlie_admission_reader": ("SELECT",)}
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")
COLUMN_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "REFERENCES")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _bound_and_lock(connection):
    version = connection.execute("show server_version_num").fetchone()[0]
    if int(version) < 170000:
        raise RuntimeError("charlie_access_requires_postgresql17")
    for name, maximum in (("lock_timeout", 3000), ("statement_timeout", 30000)):
        current = int(connection.execute("select setting from pg_catalog.pg_settings where name=%s", (name,)).fetchone()[0])
        bound = min(current, maximum) if current else maximum
        connection.execute("select pg_catalog.set_config(%s,%s,true)", (name, f"{bound}ms"))
    # One fixed lock order excludes concurrent mission/history writers only for
    # the bounded transaction. No external call is made while these locks exist.
    connection.execute("lock table only public.charlie_missions, public.charlie_mission_events in share row exclusive mode")


def _history(connection):
    result = {}
    for table, key in (("public.charlie_missions", "mission_id"), ("public.charlie_mission_events", "event_id")):
        digest = hashlib.sha256()
        count = 0
        # Constants above are not caller-controlled SQL identifiers. A named
        # cursor bounds memory without sampling or omitting any historical row.
        with connection.cursor(name="charlie_access_" + uuid.uuid4().hex) as cursor:
            cursor.execute(f"select to_jsonb(t)::text from only {table} t order by {key}")
            while rows := cursor.fetchmany(500):
                for (raw,) in rows:
                    payload = raw.encode()
                    digest.update(len(payload).to_bytes(8, "big"))
                    digest.update(payload)
                    count += 1
        result[table] = {"rows": count, "sha256": digest.hexdigest()}
    return result


def _access(connection):
    columns = connection.execute("""select n.nspname||'.'||c.relname,a.attname
        from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
        join pg_catalog.pg_attribute a on a.attrelid=c.oid
        where (n.nspname||'.'||c.relname)=any(%s) and a.attnum>0 and not a.attisdropped
        order by 1,a.attnum""", (list(RELATIONS),)).fetchall()
    if {row[0] for row in columns} != set(RELATIONS):
        raise RuntimeError("charlie_access_relation_missing")
    effective = [list(row) for row in connection.execute("""with roles as (
        select unnest(%s::text[]) as name), relations as (select unnest(%s::text[]) as name),
        columns as (select n.nspname||'.'||c.relname as relation,a.attname as name
          from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
          join pg_catalog.pg_attribute a on a.attrelid=c.oid and a.attnum>0 and not a.attisdropped
          where (n.nspname||'.'||c.relname)=any(%s))
        select r.name,t.name,''::text,p.name,has_table_privilege(r.name,t.name,p.name)
        from roles r cross join relations t cross join unnest(%s::text[]) p(name)
        union all select r.name,c.relation,c.name,p.name,
          has_column_privilege(r.name,c.relation,c.name,p.name)
        from roles r cross join columns c cross join unnest(%s::text[]) p(name)
        order by 1,2,3,4""", (list((*PUBLIC_CLIENTS, *BACKENDS)), list(RELATIONS), list(RELATIONS),
                              list(TABLE_PRIVILEGES), list(COLUMN_PRIVILEGES))).fetchall()]
    schema_usage = dict(connection.execute("select name,has_schema_privilege(name,'public','USAGE') from unnest(%s::text[]) r(name)",
                                           (list(BACKENDS),)).fetchall())
    for role, privileges in BACKENDS.items():
        if not schema_usage[role]:
            raise RuntimeError("charlie_access_backend_schema_usage_missing:" + role)
        if any(not row[4] for row in effective if row[0] == role and not row[2] and row[3] in privileges):
            raise RuntimeError("charlie_access_backend_required_access_missing:" + role)
    # Include grantor as well as grantee: removing/recreating a different grant
    # is not permission preservation, even if the effective boolean matches.
    direct = connection.execute("""select n.nspname,c.relname,''::text,
        coalesce(gr.rolname,'PUBLIC'),coalesce(go.rolname,'PUBLIC'),x.privilege_type,x.is_grantable
        from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
        cross join lateral pg_catalog.aclexplode(coalesce(c.relacl,pg_catalog.acldefault('r',c.relowner))) x
        left join pg_catalog.pg_roles gr on gr.oid=x.grantee
        left join pg_catalog.pg_roles go on go.oid=x.grantor
        where (n.nspname||'.'||c.relname)=any(%s)
        union all
        select n.nspname,c.relname,a.attname,coalesce(gr.rolname,'PUBLIC'),coalesce(go.rolname,'PUBLIC'),x.privilege_type,x.is_grantable
        from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
        join pg_catalog.pg_attribute a on a.attrelid=c.oid and a.attnum>0 and not a.attisdropped
        cross join lateral pg_catalog.aclexplode(a.attacl) x
        left join pg_catalog.pg_roles gr on gr.oid=x.grantee
        left join pg_catalog.pg_roles go on go.oid=x.grantor
        where (n.nspname||'.'||c.relname)=any(%s) order by 1,2,3,4,5,6,7""",
        (list(RELATIONS), list(RELATIONS))).fetchall()
    role_state = connection.execute("""select rolname,rolsuper,rolinherit,rolcreaterole,rolcreatedb,
        rolcanlogin,rolreplication,rolbypassrls from pg_catalog.pg_roles order by rolname""").fetchall()
    membership = connection.execute("""select r.rolname,m.rolname,g.rolname,a.admin_option,a.inherit_option,a.set_option
        from pg_catalog.pg_auth_members a join pg_catalog.pg_roles r on r.oid=a.roleid
        join pg_catalog.pg_roles m on m.oid=a.member join pg_catalog.pg_roles g on g.oid=a.grantor
        order by 1,2,3""").fetchall()
    return {"effective": effective, "direct": [list(row) for row in direct],
            "role_state": [list(row) for row in role_state], "membership": [list(row) for row in membership]}


def security_custody(connection):
    """Stable, scoped postimage included only in security-era checkpoints."""
    access = _access(connection)
    roles = set(PUBLIC_CLIENTS) | set(BACKENDS)
    for row in access["direct"]:
        roles.update(row[3:5])
    # Include the connected membership graph: inherited authority, new recipients
    # and grantors must not change invisibly between separate runner invocations.
    while True:
        expanded = set(roles)
        for row in access["membership"]:
            if roles.intersection(row[:2]):
                expanded.update(row[:3])
        if expanded == roles:
            break
        roles = expanded
    return {"version": 1, "direct_acl": access["direct"],
            "roles": [row for row in access["role_state"] if row[0] in roles],
            "memberships": [row for row in access["membership"] if roles.intersection(row[:2])]}


def _preserved_catalog(catalog):
    value = json.loads(json.dumps(catalog))
    # Transaction-local ACL/role preservation is checked separately above; the
    # immutable checkpoint binds the complete security postimage for replay.
    value.pop("charlie_security_custody_v1", None)
    for name, principal_index in (("relation_acl", 2), ("column_acl", 3)):
        value[name] = [row for row in value[name] if row[principal_index] not in {"PUBLIC", *PUBLIC_CLIENTS}]
    return value


def snapshot(connection, catalog_reader):
    return {"history": _history(connection), "access": _access(connection),
            "catalog": catalog_reader(connection, relations=list(RELATIONS), functions=[])[0]}


def prepare(connection, catalog_reader):
    _bound_and_lock(connection)
    row = connection.execute("select description from app_private.migration_log where migration_id=%s", (MIGRATION_ID,)).fetchall()
    if row:
        raise RuntimeError("charlie_access_unreceipted_migration_log")
    return snapshot(connection, catalog_reader)


def verify(connection, catalog_reader, *, before=None):
    _bound_and_lock(connection)
    after = snapshot(connection, catalog_reader)
    if any(row[4] for row in after["access"]["effective"] if row[0] in PUBLIC_CLIENTS):
        raise RuntimeError("charlie_access_effective_public_privilege_remains")
    if any(row[3] in {"PUBLIC", *PUBLIC_CLIENTS} for row in after["access"]["direct"]):
        raise RuntimeError("charlie_access_direct_public_privilege_remains")
    if before is not None:
        if before["history"] != after["history"]:
            raise RuntimeError("charlie_access_mission_history_changed")
        prior_access, next_access = before["access"], after["access"]
        for field in ("role_state", "membership"):
            if prior_access[field] != next_access[field]:
                raise RuntimeError("charlie_access_role_state_changed")
        expected_direct = [row for row in prior_access["direct"] if row[3] not in {"PUBLIC", *PUBLIC_CLIENTS}]
        if expected_direct != next_access["direct"]:
            raise RuntimeError("charlie_access_other_acl_changed")
        if _preserved_catalog(before["catalog"]) != _preserved_catalog(after["catalog"]):
            raise RuntimeError("charlie_access_unrelated_catalog_changed")
    rows = connection.execute("select description from app_private.migration_log where migration_id=%s", (MIGRATION_ID,)).fetchall()
    if rows != [(DESCRIPTION,)]:
        raise RuntimeError("charlie_access_migration_log_mismatch")
    return {"migration_log_present": True, "effective_public_privilege_count": 0,
            "history": after["history"], "history_preserved_this_attempt": before is not None,
            "backend_access_sha256": _digest([row for row in after["access"]["effective"] if row[0] not in PUBLIC_CLIENTS]),
            "other_acl_sha256": _digest(after["access"]["direct"]),
            "catalog_sha256": _digest(after["catalog"])}
