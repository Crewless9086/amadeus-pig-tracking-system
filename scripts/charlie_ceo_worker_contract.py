"""Fixed CEO26 catalogue/preservation contract. No apply CLI or selectable SQL.

EXPECTED_SHA256 remains None until Root pins the one coherent disposable-native
catalogue capture. prepare()/verify() fail closed until then. Capture reads only
the two named catalogues, not application rows, and creates no files.
"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

from scripts import charlie_email_contract as email

MIGRATION_ID = "20261220151442_charlie_executive_worker_state"
FILENAME = MIGRATION_ID + ".sql"
DESCRIPTION = "Add disabled owner-fenced CEO supervision and isolate its existing-outbox delivery statuses."
SQL_SHA256 = "2ea7473cc81484ea8bbc06d0ed8b3896e0af6158ce2999ea4a5232aedf23697f"
PRIOR_PREFIX_SHA256 = "25b7c513a23671604fe4e196acc0406cf138492b36b43b609b3764dcc5b61e8a"
EXPECTED_SHA256 = '670590a91c5bbc52f45fdaf870318797ac0dabc5d66a9fb1da1719ec06f75659'
EXPECTED_PATH = Path(__file__).with_name("charlie_ceo_worker_catalog.json")
TABLE = "app_private.charlie_executive_worker_state"
OUTBOX = "public.charlie_notification_outbox"
RELATIONS = (TABLE,)
CAPTURE_RELATIONS = (TABLE, OUTBOX)
PARENTS = (
    "public.charlie_owner_bindings",
    "public.charlie_delegation_policies",
    OUTBOX,
)
PARENT_KEYS = ("binding_id", "policy_id", "outbox_id")
ACCESS_RELATIONS = RELATIONS + PARENTS
OLD_STATUSES = ("dead_letter", "failed", "pending", "sending", "sent")
NEW_STATUSES = tuple(sorted(OLD_STATUSES + ("ceo_failed", "ceo_pending")))
CEO_EVENTS = ("private_ceo_follow_up", "private_ceo_brief", "private_ceo_weekly_review")
STATUS_CHECK = "charlie_notification_outbox_status_check"
LANE_CHECK = "charlie_notification_outbox_ceo_lane_check"
WORKER_IDENTITY = ("app_private", "charlie_executive_worker_state")
OUTBOX_IDENTITY = ("public", "charlie_notification_outbox")
SOURCE_COLUMN_NAMES = ('binding_id', 'worker_key', 'enabled', 'activated_at', 'policy_id', 'policy_scope_sha256', 'expected_service_id', 'expected_source_revision', 'next_tick_at', 'next_sweep_at', 'wake_pending', 'generation', 'lease_id', 'owner_instance_id', 'owner_process_nonce', 'claimed_at', 'heartbeat_at', 'lease_until', 'cycle_deadline_at', 'last_cycle_id', 'last_completed_at', 'last_status', 'last_error_code', 'last_result_json', 'consecutive_failures', 'updated_at')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _constraint_rows(manifest, name):
    return [row for row in manifest["constraints"]
            if tuple(row[:2]) == OUTBOX_IDENTITY and row[2] == name]


def _outbox_status_contract(manifest, statuses):
    rows = _constraint_rows(manifest, STATUS_CHECK)
    if (len(rows) != 1 or len(rows[0]) != 8
            or rows[0][3:7] != ["c", False, False, True]
            or _parse_text_membership_check(rows[0][7], "status") != statuses):
        raise RuntimeError("ceo26_exact_outbox_status_constraint_required")
    return rows[0]


def _worker_capture_shape(manifest):
    relations = manifest["relations"]
    if (len(relations) != 1 or len(relations[0]) != 10
            or tuple(relations[0][:3]) != (*WORKER_IDENTITY, "r")
            or relations[0][4:] != ["p", True, False, "d", False, ""]):
        raise RuntimeError("ceo26_private_worker_relation_shape_required")
    columns = manifest["columns"]
    if (len(columns) != len(SOURCE_COLUMN_NAMES)
            or tuple(row[3] for row in columns) != SOURCE_COLUMN_NAMES
            or any(len(row) != 9 or tuple(row[:2]) != WORKER_IDENTITY
                   or row[2] != ordinal or row[6:8] != ["", ""]
                   for ordinal, row in enumerate(columns, 1))):
        raise RuntimeError("ceo26_exact_source_column_identities_required")
    enabled = next(row for row in columns if row[3] == "enabled")
    activated = next(row for row in columns if row[3] == "activated_at")
    if enabled[4:] != ["boolean", True, "", "", "false"] or activated[5:] != [False, "", "", ""]:
        raise RuntimeError("ceo26_disabled_default_and_nullable_activation_required")
    constraints = manifest["constraints"]
    required_named = {
        "charlie_ceo_activation_required", "charlie_ceo_lease_shape",
        "charlie_ceo_result_shape", "charlie_ceo_processed_count",
        "charlie_ceo_deferred_count", "charlie_ceo_failed_count",
        "charlie_ceo_blocked_count", "charlie_ceo_notification_count",
        "charlie_ceo_result_digest",
    }
    if (len(constraints) != 21 or not required_named <= {row[2] for row in constraints}
            or sum(row[3] == "c" for row in constraints) != 18
            or sum(row[3] == "f" for row in constraints) != 2
            or sum(row[3] == "p" for row in constraints) != 1
            or any(len(row) != 8 or tuple(row[:2]) != WORKER_IDENTITY
                   or row[4:7] != [False, False, True]
                   or not isinstance(row[7], str) or not row[7] for row in constraints)):
        raise RuntimeError("ceo26_source_constraint_shape_required")
    foreign_keys = manifest["foreign_keys"]
    wanted = {
        ("charlie_executive_worker_state_binding_id_fkey", "charlie_owner_bindings"),
        ("charlie_executive_worker_state_policy_id_fkey", "charlie_delegation_policies"),
    }
    if (len(foreign_keys) != 2 or {(row[1], row[5]) for row in foreign_keys} != wanted
            or any(len(row) != 13 or row[0] != "app_private"
                   or tuple(row[2:4]) != WORKER_IDENTITY or row[4] != "public"
                   or row[6:12] != [False, False, True, "s", "a", "r"]
                   for row in foreign_keys)):
        raise RuntimeError("ceo26_exact_restrict_foreign_keys_required")
    indexes = manifest["indexes"]
    if (len(indexes) != 1 or len(indexes[0]) != 8
            or tuple(indexes[0][:3]) != (*WORKER_IDENTITY, "charlie_executive_worker_state_pkey")
            or indexes[0][3:7] != [True, True, True, True]):
        raise RuntimeError("ceo26_exact_primary_index_required")
    if len(manifest["internal_triggers"]) != 8:
        raise RuntimeError("ceo26_complete_two_FK_trigger_sets_required")
    if any(manifest[key] for key in ("triggers", "rules", "views", "functions", "function_acl", "policies")):
        raise RuntimeError("ceo26_no_added_executable_or_access_objects_required")


def capture_expected_catalog(connection, catalog_reader):
    """Fixed fixture capture only; works while EXPECTED_SHA256 is unbound.

    The caller must apply the separately SHA-pinned final SQL in its explicit
    disposable fixture before calling this. The return is structural DATA only.
    No business rows are captured, no expected file/hash is written or selected.
    """
    worker = catalog_reader(connection, relations=[TABLE], functions=[])[0]
    outbox = catalog_reader(connection, relations=[OUTBOX], functions=[])[0]
    _worker_capture_shape(worker)
    _outbox_status_contract(outbox, NEW_STATUSES)
    lane = _constraint_rows(outbox, LANE_CHECK)
    if len(lane) != 1 or len(lane[0]) != 8 or lane[0][3:7] != ["c", False, False, True]:
        raise RuntimeError("ceo26_lane_constraint_required")
    return {
        "version": "charlie_ceo_worker_catalog_v1",
        "worker": email.normalized_structure(worker),
        "outbox": email.normalized_structure(outbox),
    }


def _expected_catalog(function_contract):
    if not isinstance(EXPECTED_SHA256, str) or not re.fullmatch(r"[0-9a-f]{64}", EXPECTED_SHA256):
        raise RuntimeError("ceo26_expected_catalogue_unbound")
    raw = EXPECTED_PATH.read_bytes()
    if sha256(raw).hexdigest() != EXPECTED_SHA256:
        raise RuntimeError("ceo26_expected_catalogue_source_changed")
    expected = json.loads(raw)
    if set(expected) != {"version", "worker", "outbox"} or expected["version"] != "charlie_ceo_worker_catalog_v1":
        raise RuntimeError("ceo26_expected_catalogue_shape_changed")
    for section in ("worker", "outbox"):
        if set(expected[section]) != set(email.STRUCTURE_KEYS):
            raise RuntimeError("ceo26_expected_structure_shape_changed")
        for row in expected[section]["internal_triggers"]:
            if len(row) != 20 or row[17] not in function_contract:
                raise RuntimeError("ceo26_expected_builtin_identity_changed")
            function = function_contract[row[17]]
            row[18], row[19] = function["arguments"], function["owner"]
    return expected


def _effective_access(connection):
    table_access, column_access, backend_missing = connection.execute("""with clients as (
        select unnest(array['anon','authenticated','service_role']) as role)
        select exists(select 1 from clients r cross join
            unnest(array['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) p(name)
            where has_table_privilege(r.role,%s,p.name)),
        exists(select 1 from clients r
            where has_any_column_privilege(r.role,%s,'SELECT,INSERT,UPDATE,REFERENCES')),
        exists(select 1 from unnest(array['SELECT','INSERT','UPDATE','DELETE']) p(name)
            where not has_table_privilege(current_user,%s,p.name))""", (TABLE, TABLE, TABLE)).fetchone()
    if table_access or column_access or backend_missing:
        raise RuntimeError("ceo26_worker_effective_access_contract_failed")


def _without_outbox_lane(manifest):
    result = deepcopy(manifest)
    result["constraints"] = [
        row for row in result["constraints"]
        if not (tuple(row[:2]) == OUTBOX_IDENTITY and row[2] in {STATUS_CHECK, LANE_CHECK})
    ]
    return result


def prepare(connection, catalog_reader):
    from scripts.charlie_admin_ledger_contract import _fk_function_contract
    # Expected DATA is mandatory before any production query or DDL admission.
    if not isinstance(EXPECTED_SHA256, str) or not re.fullmatch(r"[0-9a-f]{64}", EXPECTED_SHA256):
        raise RuntimeError("ceo26_expected_catalogue_unbound")
    builtins = _fk_function_contract(connection)
    expected = _expected_catalog(builtins)
    if connection.execute("select to_regclass(%s)", (TABLE,)).fetchone()[0] is not None:
        raise RuntimeError("ceo26_unreceipted_worker_relation")
    if connection.execute("select exists(select 1 from app_private.migration_log where migration_id=%s)", (MIGRATION_ID,)).fetchone()[0]:
        raise RuntimeError("ceo26_unreceipted_log")
    connection.execute("set local lock_timeout='1s'")
    from psycopg import sql
    connection.execute(sql.SQL("lock table {} in share mode").format(sql.SQL(",").join(
        sql.Identifier(*name.split(".")) for name in PARENTS)))
    outbox = catalog_reader(connection, relations=[OUTBOX], functions=[])[0]
    _outbox_status_contract(outbox, OLD_STATUSES)
    if _constraint_rows(outbox, LANE_CHECK):
        raise RuntimeError("ceo26_unreceipted_outbox_lane")
    if _without_outbox_lane(email.normalized_structure(outbox)) != _without_outbox_lane(expected["outbox"]):
        raise RuntimeError("ceo26_unrelated_outbox_preimage_changed")
    incompatible = connection.execute("""select exists(select 1 from only public.charlie_notification_outbox
        where left(event_type,12)='private_ceo_' and
        (event_type not in ('private_ceo_follow_up','private_ceo_brief','private_ceo_weekly_review')
         or status not in ('sending','sent','dead_letter')))""").fetchone()[0]
    if incompatible:
        raise RuntimeError("ceo26_incompatible_reserved_family_history")
    return {
        "parents": catalog_reader(connection, relations=list(PARENTS), functions=[])[0],
        "history": _parent_history(connection),
        "builtins": builtins,
        "role_custody": security_custody(connection),
    }


def verify(connection, catalog_reader, *, before=None):
    from scripts.charlie_admin_ledger_contract import _fk_function_contract
    if not isinstance(EXPECTED_SHA256, str) or not re.fullmatch(r"[0-9a-f]{64}", EXPECTED_SHA256):
        raise RuntimeError("ceo26_expected_catalogue_unbound")
    builtins = _fk_function_contract(connection)
    expected = _expected_catalog(builtins)
    if before is not None and before["builtins"] != builtins:
        raise RuntimeError("ceo26_parent_builtin_changed")
    worker = catalog_reader(connection, relations=[TABLE], functions=[])[0]
    outbox = catalog_reader(connection, relations=[OUTBOX], functions=[])[0]
    if (email.normalized_structure(worker) != expected["worker"]
            or email.normalized_structure(outbox) != expected["outbox"]):
        raise RuntimeError("ceo26_exact_catalogue_required")
    _worker_capture_shape(worker)
    _outbox_status_contract(outbox, NEW_STATUSES)
    _effective_access(connection)
    custody = security_custody(connection)
    owner = worker["relations"][0][3]
    if owner != connection.execute("select current_user").fetchone()[0]:
        raise RuntimeError("ceo26_worker_owner_must_be_current_backend")
    for row in custody["direct_acl"]:
        if ".".join(row[:2]) == TABLE and (
                row[2] != "table" or row[4] != owner or row[5] != owner or row[7] is not False):
            raise RuntimeError("ceo26_unreviewed_worker_acl")
    if connection.execute("select description from app_private.migration_log where migration_id=%s", (MIGRATION_ID,)).fetchall() != [(DESCRIPTION,)]:
        raise RuntimeError("ceo26_exact_migration_log_required")
    if before is not None:
        if connection.execute("select exists(select 1 from only app_private.charlie_executive_worker_state)").fetchone()[0]:
            raise RuntimeError("ceo26_worker_must_remain_unseeded")
        if before["history"] != _parent_history(connection):
            raise RuntimeError("ceo26_parent_history_changed")
        if any(before["role_custody"][key] != custody[key] for key in ("roles", "membership", "default_acls")):
            raise RuntimeError("ceo26_role_or_default_acl_changed")
        actual_old_acl = [row for row in custody["direct_acl"] if ".".join(row[:2]) in PARENTS]
        if before["role_custody"]["direct_acl"] != actual_old_acl:
            raise RuntimeError("ceo26_parent_acl_changed")
        parent = deepcopy(catalog_reader(connection, relations=list(PARENTS), functions=[])[0])
        created_triggers = [row for row in parent["internal_triggers"] if tuple(row[12:14]) == WORKER_IDENTITY]
        if email.normalized_structure({**worker, "internal_triggers": created_triggers})["internal_triggers"] != expected["worker"]["internal_triggers"]:
            raise RuntimeError("ceo26_parent_trigger_delta_changed")
        created_fks = [row for row in parent["foreign_keys"] if tuple(row[2:4]) == WORKER_IDENTITY]
        if created_fks != worker["foreign_keys"]:
            raise RuntimeError("ceo26_parent_fk_delta_changed")
        parent["internal_triggers"] = [row for row in parent["internal_triggers"] if row not in created_triggers]
        parent["foreign_keys"] = [row for row in parent["foreign_keys"] if row not in created_fks]
        old_status = _constraint_rows(before["parents"], STATUS_CHECK)
        if len(old_status) != 1:
            raise RuntimeError("ceo26_before_outbox_constraint_missing")
        parent["constraints"] = _without_outbox_lane(parent)["constraints"] + old_status
        parent["constraints"].sort(key=lambda row: row[:3])
        if parent != before["parents"]:
            raise RuntimeError("ceo26_unrelated_parent_catalogue_changed")
    return {
        "migration_log_present": True,
        "worker_and_outbox_catalogue_sha256": sha256(canonical({
            "worker": worker, "outbox": outbox,
        })).hexdigest(),
        "security_custody_sha256": sha256(canonical(custody)).hexdigest(),
        "public_client_access": False,
        "parent_history_preserved_this_attempt": before is not None,
        "worker_seed_or_activation_performed": False,
    }


def _parse_text_membership_check(definition: str, column: str) -> tuple[str, ...]:
    """Accept only PostgreSQL's positive equality/ANY rendering for a text check."""

    compact = re.sub(r"\s+", "", definition)
    escaped_column = re.escape(column)
    single = re.fullmatch(
        rf"CHECK\(\({escaped_column}='([a-z0-9_]+)'::text\)\)",
        compact,
    )
    if single:
        return (single.group(1),)
    array = re.fullmatch(
        rf"CHECK\(\({escaped_column}=ANY\(ARRAY\[(.+)\]\)\)\)",
        compact,
    )
    if not array:
        raise RuntimeError(f"migration_readback_constraint_structure_mismatch:{definition}")
    values = []
    for member in array.group(1).split(","):
        parsed = re.fullmatch(r"'([a-z0-9_]+)'::text", member)
        if not parsed:
            raise RuntimeError(
                f"migration_readback_constraint_structure_mismatch:{definition}"
            )
        values.append(parsed.group(1))
    if len(values) != len(set(values)):
        raise RuntimeError(f"migration_readback_constraint_duplicate_value:{definition}")
    return tuple(sorted(values))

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
