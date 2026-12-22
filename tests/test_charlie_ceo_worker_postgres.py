"""One opt-in, non-destructive CEO worker native PostgreSQL qualification.

Root must create the exact empty disposable DB and verify cluster custody first.
This file never creates/drops a database or role, resets data, or calls providers.
Every concurrency participant uses a separate real TLS psycopg connection.
"""
import copy
import hashlib
import json
import os
import re
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
URL = os.environ.get("CHARLIE_CEO_TEST_DATABASE_URL")
CATALOG_OUTPUT = os.environ.get("CHARLIE_CEO_TEST_CATALOG_OUTPUT")
EXPECTED_CATALOG_OUTPUT = Path("C:/Amadeus/.runtime/charlie-phase-one-runtime/evidence/ceo-programme-20261220/native-postgres-proposal01/fixture-output01/scripts/charlie_ceo_worker_catalog.json")
CA_SHA256 = "3584b231e4a97b3ada853323a41176a23cd188590f55becd1a096253f36b08c7"
MIGRATIONS = (
    ("202605210001_foundation_migration_log.sql", "1bf700f3499ed3170ac722c260cacd40262bfaf01cd6fbb9bde57d5c30d1d06e"),
    ("202606300001_create_charlie_mission_queue.sql", "12c1ffc9b8dfaa2d9effc01cf2504f1c232f929f7be27673ee3369cb4ab1f651"),
    ("202607170001_create_charlie_executive_control_plane.sql", "08d5156bd35ef55a99ae81a3b08a3b4aa82db850854310e2b5d21a8558f201cc"),
    ("202607170002_create_charlie_private_executive_interface.sql", "1dd9ae014c4fd0ab296fa359c99d6b8adf0d339e6f578d5c87bd62ed216d58f8"),
    ("202607190001_create_operational_event_fabric.sql", "8822984f7d417887a53e5845f693ab9e4a70d43761efa51baf11c2ed59575b5e"),
    ("202612040001_create_charlie_admin_work_items.sql", "a75355039a36b60bce5f20b0b76571f0c33f66d227e8f0c2580ba98ed71762cd"),
    ("20261220151442_charlie_executive_worker_state.sql", "2ea7473cc81484ea8bbc06d0ed8b3896e0af6158ce2999ea4a5232aedf23697f"),
)
RUNTIME_SOURCE_PINS = {
    "app.py": "b538debb7cc9b8d6d29ad8755f45527059c930785de6e0f92d3824a828de28b4",
    "modules/agents/charlie_release_auditor.py": "4bcfbf5ca2d5899f754e0ee5170de2f3266728fff2ae832ac248f96f218f2b1e",
    "modules/beacon/media_library.py": "c279e3659d1ef48fd41600a03273f83a2309bb91dcb307d23f657c1586663e9b",
    "modules/beacon/workforce.py": "24094195587bfb226eb7624e25a6a369de637f897fb8e3781dc31182a0656cc4",
    "modules/charlie/admin_work.py": "3afac1b42b9597d2ac1e60e9dd7843137f417e6997faa074b38bb316f2446d30",
    "modules/charlie/anthropic_provider.py": "5e17160b15e6af3f01bfed5ea46e06721f574908b893d390134b8c45fbb2a509",
    "modules/charlie/delegated_governance.py": "3c0b89814a92816ad9b40525804467f7c6110ace43eea3739448ac95d04b8373",
    "modules/charlie/email_runtime.py": "7f3743f48aa6a14986a53bfdf8a3caacb64a8fb5cc58b5d45691a9f39960c8c3",
    "modules/charlie/email_store.py": "1b70c14f08c401c2cfbebe67cf3d119dd4a84ec9a6aa8fb4806e2e92b3eabb0b",
    "modules/charlie/execution_bridge.py": "ebecdd934fc6180cbe46cbf4fd5c125f700769be9087d1faf9cab39d1577cfac",
    "modules/charlie/executive_runtime.py": "b932ce2687368397b8676a9ff4327fff0521ef67758daec914edf4c2850827c6",
    "modules/charlie/executive_store.py": "c1126f7a61d60ed5c47e77538636300a8b73e2e450fe9d145552fbb5ba026a42",
    "modules/charlie/mission_store.py": "3d0bac9eda2d07879a8208296360b32c7b4af7315c4ebec3e549a05554667f36",
    "modules/charlie/private_briefing.py": "7f219654241ee5c4ac900d885b19bc45ea4579af251d6c37bb7e230ae96b4275",
    "modules/charlie/private_executive.py": "754cfe1631a87254355db7202db67ac0bc41b420ef11847d306a9a08578fa8da",
    "modules/charlie/private_planner.py": "ea1bd921503c7e3e504610f5d31ac919b45a2cc238a938b77266f8374b2a70f5",
    "modules/charlie/private_runtime.py": "c693e48e3e31f625a9edd591ceb5771be43bb2b37d52643b73d68e20449862e6",
    "modules/charlie/private_store.py": "95876cc795b69599aaa99b28b7bcc3bde39b7cea8a018b911c2ec9f023cd83ee",
    "modules/charlie/private_tools.py": "ce7943d35f78b5286510c0f95f64712f8bc34a8f86fec9e585348f38a8d74fa2",
    "modules/charlie/routes.py": "07faf2369aadb02c0fc10fe7de8a7d13a37f550b2ac154d402fb36d7725b4d00",
    "modules/oom_sakkie/model_budget.py": "5c4516df634dd307a8fb991fbb8b21ab183e43f86dfb2801c5f75da2370b074b",
    "modules/orders/order_supabase_read.py": "e159ddf854195f00bf154d201dadd835dff37ea1ed3e8198b1e8290b4d52556b",
    "modules/pig_weights/farm_supabase_read_service.py": "97ee2def1ba409ac286a8be05c203e4d57d0c15384abd3e844167e08f11d7656",
    "modules/sales/beacon_campaign.py": "6a503c932cb5fe3761671b0b5ab47e888551591508d7a01dd05f8df7fde42d56",
    "modules/sales/conversation_learning.py": "79328a2a28ffa92b72a17f34373ad1a2526d1cf55fa6f2d2f0874fae79f1805a",
    "scripts/charlie_ceo_worker_contract.py": "591b7b00be6ae571a9dc39dcd98d1cce0e1aded48f4233ab59ee3263670ab3bf",
    "scripts/charlie_mission_pickup.py": "2a49315a147d818ffc7703f3702cc407ef455e484c2ea28bf252da7e49e34df7",
    "scripts/run_render_production_migrations.py": "97f2f1d15a6a1e29080e8edfa306ceaaf57a237c9741a0a07e0d2f02f64b1ca3"
}
# Test-only prerequisites: no farm migration or refresh function is applied.
SUPERSESSION_MIGRATION = 'supabase/migrations/202607300001_create_litter_supersession_rail.sql'
SUPERSESSION_MIGRATION_SHA256 = '1c31d0299c86e0d1afd2638b3ec857bdc7a14c123e21cd666c12820236e579f1'
SUPERSESSION_GUARD_BODY_BYTES = 555
SUPERSESSION_GUARD_BODY_SHA256 = 'ee6f8f45550a8b920739e08bd103e62e53f27447c4eca08731a8afd7ed019fa9'
SUPERSESSION_TRIGGER_ROW = ['public', 'charlie_notification_outbox', 'reject_superseded_pig_fact', 'O', 31, 'CREATE TRIGGER reject_superseded_pig_fact BEFORE INSERT OR DELETE OR UPDATE ON public.charlie_notification_outbox FOR EACH ROW EXECUTE FUNCTION reject_superseded_pig_fact()', 'public.reject_superseded_pig_fact', '', 'postgres']
# Only this published Gmail prerequisite is used; no Gmail schema/ACL install.
OUTBOX_RLS_MIGRATION = 'supabase/migrations/20261206112436_charlie_gmail_readonly_admin.sql'
OUTBOX_RLS_MIGRATION_SHA256 = '0f5f24ac9d790911c724ed7f988cfee364ac768836e4d9e2ed562d0f44a2c3ac'
OUTBOX_RLS_STATEMENT = 'alter table public.charlie_notification_outbox enable row level security;'
RESOURCE = "github_repository:Crewless9086/amadeus-pig-tracking-system"
COUNTS = {name: 0 for name in ("processed_count", "deferred_count", "failed_count",
                              "blocked_count", "notification_queued_count")}


def _validated_target(candidate):
    """Pure explicit target validation before connection, credentials or SQL."""
    if not isinstance(candidate, str) or not candidate:
        raise AssertionError("explicit disposable URL required")
    try:
        target = urlsplit(candidate)
        query = parse_qs(target.query, keep_blank_values=True, strict_parsing=True)
        if (target.scheme not in {"postgres", "postgresql"} or target.hostname != "localhost"
                or target.port != 55502 or unquote(target.path) != "/charlie_phase_two_test"
                or target.fragment or not target.username or any(len(value) != 1 for value in query.values())
                or not set(query) <= {"sslmode", "sslrootcert", "connect_timeout", "hostaddr", "application_name"}
                or query.get("sslmode") != ["verify-full"] or query.get("connect_timeout") != ["3"]
                or query.get("hostaddr") != ["127.0.0.1"]
                or not query.get("sslrootcert", [""])[0]):
            raise ValueError("target mismatch")
    except (ValueError, KeyError):
        raise AssertionError("refusing target outside exact disposable TLS scope") from None
    return Path(query["sslrootcert"][0])


def _supersession_fixture_prerequisite():
    """Published guard plus minimal synthetic dependency, not a farm migration."""
    raw = (ROOT / SUPERSESSION_MIGRATION).read_bytes()
    if hashlib.sha256(raw).hexdigest() != SUPERSESSION_MIGRATION_SHA256:
        raise AssertionError("published supersession source pin mismatch")
    source = raw.decode("utf-8")
    start = source.index("create or replace function public.reject_superseded_pig_fact()")
    end = source.index("\n$$;", start) + len("\n$$;")
    statement = source[start:end]
    body = statement.split("as $$", 1)[1].rsplit("$$;", 1)[0].encode("utf-8")
    if (len(body) != SUPERSESSION_GUARD_BODY_BYTES
            or hashlib.sha256(body).hexdigest() != SUPERSESSION_GUARD_BODY_SHA256):
        raise AssertionError("exact published supersession guard body required")
    return ("-- TEST ONLY: synthetic dependency; not the complete farm supersession rail.\n"
            "CREATE TABLE public.litter_cohort_dispositions(pig_id text PRIMARY KEY);\n"
            + statement + "\n"
            "CREATE TRIGGER reject_superseded_pig_fact BEFORE INSERT OR DELETE OR UPDATE "
            "ON public.charlie_notification_outbox FOR EACH ROW "
            "EXECUTE FUNCTION public.reject_superseded_pig_fact();")


def _pinned_schema():
    bodies = []
    for relative, expected in MIGRATIONS:
        raw = (ROOT / "supabase/migrations" / relative).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise AssertionError("migration source pin mismatch: " + relative)
        # The exact tracked DDL must be transaction-owner neutral. Never
        # rewrite SQL: a standalone marker is a source-contract refusal.
        decoded = raw.decode("utf-8-sig")
        if re.search(r"(?im)^\s*(?:begin|commit)\s*;\s*$", decoded):
            raise AssertionError("migration must leave transaction ownership to the fixture")
        if relative == "20261220151442_charlie_executive_worker_state.sql":
            rls_raw = (ROOT / OUTBOX_RLS_MIGRATION).read_bytes()
            if (hashlib.sha256(rls_raw).hexdigest() != OUTBOX_RLS_MIGRATION_SHA256
                    or rls_raw.decode("utf-8").splitlines()[67] != OUTBOX_RLS_STATEMENT):
                raise AssertionError("exact published outbox RLS prerequisite required")
            bodies.append(OUTBOX_RLS_STATEMENT)
            bodies.append(_supersession_fixture_prerequisite())
        bodies.append(decoded)
    for relative, expected in RUNTIME_SOURCE_PINS.items():
        if expected is None or hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() != expected:
            raise AssertionError("final runtime source pin required: " + relative)
    return "\n".join(bodies)


class TargetGuardTests(unittest.TestCase):
    def test_default_and_foreign_targets_refuse_without_sql(self):
        for value in (None, "", "postgresql://postgres@localhost:55502/charlie_phase_two_test?sslmode=verify-full&sslrootcert=synthetic&connect_timeout=3", "postgresql://x@remote:55502/charlie_phase_two_test",
                      "postgresql://x@localhost:5432/charlie_phase_two_test",
                      "postgresql://x@localhost:55502/postgres",
                      "postgresql://x@127.0.0.1:55502/charlie_phase_two_test"):
            with self.subTest(value=value), self.assertRaises(AssertionError):
                _validated_target(value)


class _CommitBoundary:
    """Actual connection, deterministic acknowledgement fault; never fake SQL.

    before=True rolls back real writes before commit. Otherwise the real commit
    succeeds, then the acknowledgement raises. No real network fault is claimed.
    """
    def __init__(self, connection, *, before=False):
        self.connection, self.before = connection, before
    def __getattr__(self, name): return getattr(self.connection, name)
    def __enter__(self): self.connection.__enter__(); return self
    def __exit__(self, kind, value, traceback):
        if kind is not None:
            return self.connection.__exit__(kind, value, traceback)
        if self.before:
            self.connection.rollback(); self.connection.close()
            raise ConnectionError("synthetic failure before commit")
        self.connection.__exit__(kind, value, traceback)
        raise ConnectionError("synthetic lost acknowledgement after actual commit")


@unittest.skipUnless(URL, "CHARLIE_CEO_TEST_DATABASE_URL absent; native case not selected")
class CharlieCeoWorkerPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ca = _validated_target(URL)
        if hashlib.sha256(ca.read_bytes()).hexdigest() != CA_SHA256:
            raise AssertionError("local public CA pin mismatch")
        schema = _pinned_schema()
        if (not CATALOG_OUTPUT or Path(CATALOG_OUTPUT).resolve() != EXPECTED_CATALOG_OUTPUT.resolve()
                or EXPECTED_CATALOG_OUTPUT.exists()):
            raise AssertionError("exact fresh R catalog output selection required")
        if os.environ.get("CHARLIE_CEO_TEST_INSTALL_EMPTY_SCHEMA") != "1":
            raise AssertionError("Root empty-schema installation selection required")
        import psycopg
        cls.psycopg = psycopg
        # No product import occurs before target/source/CA guards and DB identity.
        with psycopg.connect(URL) as connection:
            if not connection.pgconn.ssl_in_use or connection.info.dbname != "charlie_phase_two_test":
                raise AssertionError("actual disposable TLS identity mismatch")
            connection.execute("SET LOCAL statement_timeout='3000ms'")
            connection.execute("SET LOCAL lock_timeout='1000ms'")
            connection.execute("SET LOCAL idle_in_transaction_session_timeout='10000ms'")
            identity = connection.execute("select current_database(),current_setting('server_version_num'),host(inet_server_addr()),inet_server_port()").fetchone()
            if identity != ("charlie_phase_two_test", "170012", "127.0.0.1", 55502):
                raise AssertionError("actual cluster identity mismatch")
            roles = connection.execute("select rolname from pg_roles where rolname=any(%s::text[]) order by rolname",
                                       (["anon", "authenticated", "service_role"],)).fetchall()
            if roles != [("anon",), ("authenticated",), ("service_role",)]:
                raise AssertionError("existing role prerequisites missing; never create roles")
            occupied = connection.execute("""select n.nspname,c.relname from pg_class c join pg_namespace n on n.oid=c.relnamespace
                where n.nspname in ('public','app_private') and c.relkind in ('r','p','v','m','S','f')
                order by n.nspname,c.relname""").fetchall()
            if occupied:
                raise AssertionError("Root-created DB must be empty; never reset existing objects")
            connection.execute(schema)
            # One schema-only post-apply observation in this SAME fixture DB.
            # Existing runner snapshot and Gmail normalizer remain authoritative.
            from scripts import charlie_ceo_worker_contract as charlie_ceo
            from scripts import run_render_production_migrations as rail
            catalog = charlie_ceo.capture_expected_catalog(connection, rail._catalog_snapshot)
            catalog_bytes = charlie_ceo.canonical(catalog)
            if not isinstance(catalog_bytes, bytes):
                raise AssertionError("fixed catalog canonical bytes required")
        EXPECTED_CATALOG_OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        with EXPECTED_CATALOG_OUTPUT.open("xb") as output:
            output.write(catalog_bytes)
        cls.catalog_sha256 = hashlib.sha256(catalog_bytes).hexdigest()
        print(json.dumps({"status":"NATIVE_ENTRY26_CATALOG_CAPTURED", "bytes":len(catalog_bytes),
                          "sha256":cls.catalog_sha256}))
        from modules.charlie import executive_store, admin_work, email_store, private_briefing
        cls.store, cls.admin, cls.email, cls.briefing = executive_store, admin_work, email_store, private_briefing
        # Exact guarded local CA DATA for the new-name strict utility branch.
        # Restore module data after this one native class; runtime code is unchanged.
        cls.addClassCleanup(setattr, email_store, "DATABASE_CA", email_store.DATABASE_CA)
        cls.addClassCleanup(setattr, email_store, "DATABASE_CA_SHA256", email_store.DATABASE_CA_SHA256)
        email_store.DATABASE_CA, email_store.DATABASE_CA_SHA256 = ca, CA_SHA256

    def setUp(self):
        suffix = uuid.uuid4().hex
        self.binding, self.thread, self.goal = "OWNER-NATIVE-"+suffix, "THREAD-NATIVE-"+suffix, "GOAL-NATIVE-"+suffix
        self.source = "MSG-" + suffix[:20].upper()
        self.chat = str(int(suffix[:12], 16))
        self.policy = "POLICY-CEO-NATIVE"
        self.identity = {"service_id": "srv-native", "source_revision": "a"*40,
                         "instance_id": "srv-native-instance", "process_nonce": str(uuid.uuid4())}
        self.connections, self.backend_pids = [], set()
        self.connection_lock = threading.Lock()
        self.scope = {"version": "charlie_ceo_scope_v1", "binding_id": self.binding,
            "allowed_capabilities": ["charlie.ceo.worker", "github_pr_scope_read", "read_admin_work_items", "private_ceo_notify"],
            "allowed_resource_ids": [RESOURCE, "charlie_owner:"+self.binding, "telegram_private:"+self.chat],
            "allowed_goal_ids": [self.goal]}
        self.scope_sha = self.store._ceo_scope(self.scope, self.binding)
        with self.fixture() as connection:
            connection.execute("insert into public.charlie_owner_bindings(binding_id,telegram_user_id,telegram_chat_id) values (%s,%s,%s)", (self.binding,self.chat,self.chat))
            connection.execute("insert into public.charlie_conversation_threads(thread_id,binding_id) values (%s,%s)", (self.thread,self.binding))
            connection.execute("insert into public.charlie_conversation_messages(message_id,thread_id,role,content) values (%s,%s,'owner','Synthetic native read request')", (self.source,self.thread))
            connection.execute("insert into public.charlie_executive_goals(goal_id,title) values (%s,'Synthetic CEO native fixture')", (self.goal,))
            connection.execute("""insert into public.charlie_delegation_policies(policy_id,capability,scope_json,authority_tier,enabled,max_actions,max_cost)
                values (%s,'charlie.ceo.worker',%s::jsonb,'auto',true,1000,0)
                on conflict(policy_id) do update set scope_json=excluded.scope_json,enabled=true,expires_at=null,max_actions=1000,max_cost=0""", (self.policy,json.dumps(self.scope)))
            connection.execute("""insert into app_private.charlie_executive_worker_state
                (binding_id,policy_id,policy_scope_sha256,expected_service_id,expected_source_revision,enabled,activated_at)
                values (%s,%s,%s,%s,%s,true,clock_timestamp())""",
                (self.binding,self.policy,self.scope_sha,self.identity["service_id"],self.identity["source_revision"]))

    def tearDown(self):
        self.assertTrue(all(connection.closed for connection in self.connections), "all real connections must close")

    def connect(self, dsn):
        selected_ca = _validated_target(URL)
        from psycopg.conninfo import conninfo_to_dict
        selected, effective = conninfo_to_dict(URL), conninfo_to_dict(dsn)
        # Accept the normal utility's equivalent URL or keyword serialization,
        # never a different target, role, option set or local certificate.
        if set(effective) != set(selected):
            raise AssertionError("native effective target field set changed")
        for fields in (selected, effective):
            fields["sslrootcert"] = str(Path(fields["sslrootcert"]).resolve(strict=True))
        if (effective != selected
                or hashlib.sha256(selected_ca.read_bytes()).hexdigest() != CA_SHA256):
            raise AssertionError("native effective target must equal exact selected URL")
        connection = self.psycopg.connect(dsn)
        try:
            params = connection.info.get_parameters()
            if (not connection.pgconn.ssl_in_use or connection.info.dbname != "charlie_phase_two_test"
                    or connection.info.host != "localhost" or connection.info.port != 55502
                    or connection.info.user != selected["user"] or params.get("sslmode") != "verify-full"
                    or Path(params.get("sslrootcert", "")).resolve(strict=True) != selected_ca.resolve(strict=True)):
                raise AssertionError("native connection identity changed")
        except BaseException:
            connection.close()
            raise
        with self.connection_lock:
            self.connections.append(connection); self.backend_pids.add(connection.info.backend_pid)
        return connection

    @property
    def db(self): return {"database_url": URL, "connect_factory": self.connect}

    @contextmanager
    def fixture(self, *, read_only=False):
        # Reuse the qualified first-SQL client bootstrap and effective minima.
        # The exact local TLS allowlist remains owned by connect().
        with self.email.transaction(database_url=URL, connect_factory=self.connect,
                read_only=read_only, repeatable_read=read_only) as cursor:
            yield cursor.connection

    def scalar(self, query, params=()):
        with self.fixture(read_only=True) as connection:
            return connection.execute(query, params).fetchone()[0]

    def claim(self, identity=None, **extra):
        body, code = self.store.claim_ceo_tick(self.binding, identity or self.identity, **{**self.db, **extra})
        self.assertEqual(code, 200, body)
        return body

    def finish(self, lease):
        return self.store.finish_ceo_tick(lease, {"status":"succeeded","error_code":"","counts":dict(COUNTS),"sweep_completed":False}, **self.db)

    def expire(self):
        # Synthetic fixture aging in this exact disposable DB only. DB clock is
        # real; every lease-shape inequality remains true. No sleeps/retiming of
        # an operation result or production evidence is used.
        with self.fixture() as connection:
            connection.execute("""with db as materialized(select clock_timestamp() ts)
                update app_private.charlie_executive_worker_state set claimed_at=db.ts-interval '121 seconds',
                heartbeat_at=db.ts-interval '121 seconds',cycle_deadline_at=db.ts-interval '31 seconds',
                lease_until=db.ts-interval '1 second' from db where binding_id=%s""", (self.binding,))

    def typed_work(self):
        descriptor = {"version":"charlie_admin_task_v1","type":"github_pr_scope_read","binding_id":self.binding,
            "policy_id":self.policy,"goal_id":self.goal,"capability":"github_pr_scope_read","resource_id":RESOURCE,
            "effect":"read_only","arguments":{"repository":"Crewless9086/amadeus-pig-tracking-system","pull_request_number":1524}}
        evidence = {"admin_task":descriptor,"admin_task_sha256":self.admin.admin_task_sha256(descriptor)}
        work = "AWI-"+uuid.uuid4().hex[:20].upper()
        with self.fixture() as connection:
            connection.execute("""insert into public.charlie_admin_work_items
                (work_item_id,binding_id,source_message_id,title,assigned_agent,evidence)
                values (%s,%s,%s,'Synthetic PR read','charlie-release-auditor',%s::jsonb)""", (work,self.binding,self.source,json.dumps(evidence)))
        return self.admin.get_work_item(self.binding,work,read_bounded=True,**self.db)[0]["work_item"]

    def typed_result(self):
        return {"success":True,"read_completed":True,"capability":"github_pr_scope_read","write_authority":False,
            "review_target":{"repository":"Crewless9086/amadeus-pig-tracking-system","pull_request_number":1524},
            "confidence":.99,"sources":[{"name":"synthetic provider metadata"}],"freshness":{"mode":"synthetic"},
            "agent":{"agent_id":"charlie-release-auditor","run_id":"ARUN-native-synthetic","evidence_sufficient":True}}

    def prepare_followup(self, claimed):
        item = {"follow_up_id":"FOLLOW-NATIVE-"+uuid.uuid4().hex,"binding_id":self.binding,"status":"pending",
                "due_at":"2000-01-01T00:00:00+00:00"}
        snapshot = {"thread_id":self.thread,"chat_id":self.chat}
        with self.fixture() as connection:
            connection.execute("update public.charlie_conversation_threads set open_context_json=%s::jsonb where thread_id=%s",
                               (json.dumps({"scheduled_reads_v1":[item]}),self.thread))
        subject = hashlib.sha256((self.binding+item["follow_up_id"]).encode()).hexdigest()
        lease, contract = claimed["lease"], claimed["policy_contract"]
        held = self.briefing._ceo_claim_followup(self.store,lease,contract,snapshot,item,"read_admin_work_items",
            "charlie_owner:"+self.binding,self.goal,subject,self.db)
        self.assertIsNotNone(held)
        return snapshot, held, subject

    def queue_followup(self, claimed, prepared, db=None):
        snapshot, held, subject = prepared
        return self.briefing._ceo_finish_followup(self.store,claimed["lease"],claimed["policy_contract"],snapshot,held,
            self.goal,"read_admin_work_items","charlie_owner:"+self.binding,subject,[{"success":True}],
            "Synthetic safe read report",db or self.db)

    def read_followup(self):
        return self.scalar("select open_context_json->'scheduled_reads_v1'->0 from public.charlie_conversation_threads where thread_id=%s", (self.thread,))

    def test_real_claim_race_and_stale_generation_fence(self):
        barrier = threading.Barrier(2)
        def attempt(_):
            identity = dict(self.identity,process_nonce=str(uuid.uuid4()))
            barrier.wait(timeout=5)
            return self.store.claim_ceo_tick(self.binding,identity,**self.db)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt,range(2)))
        self.assertEqual(sorted(code for _,code in results),[200,409])
        lease = next(body["lease"] for body,code in results if code==200)
        self.assertGreaterEqual(len(self.backend_pids),2)
        self.assertGreaterEqual(self.store.heartbeat_ceo_tick(dict(lease,generation=lease["generation"]+1),**self.db)[1],400)
        self.assertEqual(self.store.heartbeat_ceo_tick(lease,**self.db)[1],200)

    def test_late_admin_result_and_interrupted_hold_preserve_unknown(self):
        first = self.claim(); item = self.typed_work()
        claimed, code = self.admin.claim_typed_worker_run(self.binding,item["work_item_id"],worker_lease=first["lease"],expected_version=self.admin.work_version(item),**self.db)
        self.assertEqual(code,200)
        self.expire(); second = self.claim(dict(self.identity,process_nonce=str(uuid.uuid4())))
        result, code = self.admin.record_typed_worker_result(self.binding,item["work_item_id"],worker_lease=first["lease"],
            command_id=claimed["command_id"],expected_run_id=claimed["run_claim"],result=self.typed_result(),**self.db)
        self.assertGreaterEqual(code,400); self.assertFalse(result["success"])
        current = self.admin.get_work_item(self.binding,item["work_item_id"],read_bounded=True,**self.db)[0]["work_item"]
        held, code = self.admin.reconcile_interrupted_admin_task(self.binding,item["work_item_id"],worker_lease=second["lease"],expected_version=self.admin.work_version(current),**self.db)
        self.assertEqual(code,200); self.assertFalse(held["retry_permitted"])
        self.assertEqual(held["work_item"]["status"],"waiting_external")
        self.assertFalse(held["work_item"]["evidence"]["read_completed"])
        self.assertGreaterEqual(self.admin.claim_typed_worker_run(self.binding,item["work_item_id"],worker_lease=second["lease"],expected_version=self.admin.work_version(held["work_item"]),**self.db)[1],400)

    def test_wake_races_real_finish_without_lost_wakeup(self):
        claimed = self.claim(); barrier = threading.Barrier(2)
        def wake(): barrier.wait(timeout=5); return self.store.request_ceo_wake(self.binding,reason="owner_request",**self.db)
        def finish(): barrier.wait(timeout=5); return self.finish(claimed["lease"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            a,b = pool.submit(wake),pool.submit(finish)
            self.assertEqual(a.result(timeout=10)[1],200); self.assertEqual(b.result(timeout=10)[1],200)
        self.assertTrue(self.scalar("select wake_pending and next_tick_at<=clock_timestamp() from app_private.charlie_executive_worker_state where binding_id=%s",(self.binding,)))

    def test_actual_notify_outbox_followup_roll_back_together_then_commit(self):
        claimed = self.claim(); prepared = self.prepare_followup(claimed)
        before = self.read_followup()
        before_count = self.scalar("select count(*) from public.charlie_control_commands where policy_id=%s",(self.policy,))
        rollback_db = {"database_url":URL,"connect_factory":lambda dsn:_CommitBoundary(self.connect(dsn),before=True)}
        with self.assertRaises(ConnectionError): self.queue_followup(claimed,prepared,rollback_db)
        self.assertEqual(self.read_followup(),before)
        self.assertEqual(self.scalar("select count(*) from public.charlie_control_commands where policy_id=%s",(self.policy,)),before_count)
        self.assertEqual(self.scalar("select count(*) from public.charlie_notification_outbox where payload_json->>'binding_id'=%s",(self.binding,)),0)
        queued = self.queue_followup(claimed,prepared)
        entry = self.read_followup()
        self.assertEqual((entry["status"],entry["outbox_id"],entry["command_id"]),("queued",queued["outbox_id"],queued["command_id"]))
        self.assertEqual(self.scalar("select status from public.charlie_notification_outbox where outbox_id=%s",(queued["outbox_id"],)),"ceo_pending")

    def test_cross_tick_queued_notification_and_matching_receipt_commit_atomically(self):
        first = self.claim(); queued = self.queue_followup(first,self.prepare_followup(first))
        self.assertEqual(self.finish(first["lease"])[1],200)
        self.assertEqual(self.store.request_ceo_wake(self.binding,reason="owner_request",**self.db)[1],200)
        second = self.claim(dict(self.identity,process_nonce=str(uuid.uuid4())))
        items, code = self.store.claim_private_ceo_outbox(second["lease"],**self.db)
        self.assertEqual(code,200); self.assertEqual(len(items["items"]),1)
        item = items["items"][0]
        receipt = {"telegram_message_id":123,"telegram_chat_id":self.chat,"telegram_date":1797770000}
        result, code = self.store.complete_private_ceo_outbox(second["lease"],queued["outbox_id"],claim_id=item["claim_id"],expected_attempt=item["expected_attempt"],sent=True,delivery_receipt=receipt,**self.db)
        self.assertEqual(code,200); self.assertEqual(result["status"],"sent")
        self.assertEqual(self.read_followup()["status"],"delivered")
        self.assertEqual(self.scalar("select status from public.charlie_control_commands where command_id=%s",(queued["command_id"],)),"succeeded")

    def test_mismatched_followup_refuses_completion_without_partial_delivery(self):
        claimed = self.claim(); queued = self.queue_followup(claimed,self.prepare_followup(claimed))
        item = self.store.claim_private_ceo_outbox(claimed["lease"],**self.db)[0]["items"][0]
        with self.fixture() as connection:
            connection.execute("update public.charlie_conversation_threads set open_context_json=jsonb_set(open_context_json,'{scheduled_reads_v1,0,outbox_id}',to_jsonb('OUT-OTHER'::text)) where thread_id=%s",(self.thread,))
        result, code = self.store.complete_private_ceo_outbox(claimed["lease"],queued["outbox_id"],claim_id=item["claim_id"],expected_attempt=item["expected_attempt"],sent=True,delivery_receipt={"telegram_message_id":123,"telegram_chat_id":self.chat,"telegram_date":1797770000},**self.db)
        self.assertEqual(code,409); self.assertFalse(result["success"])
        self.assertEqual(self.scalar("select status from public.charlie_notification_outbox where outbox_id=%s",(queued["outbox_id"],)),"sending")
        self.assertEqual(self.scalar("select status from public.charlie_control_commands where command_id=%s",(queued["command_id"],)),"authorized")

    def test_unknown_claim_commit_reconciles_actual_row_without_claim_replay(self):
        factory = lambda dsn:_CommitBoundary(self.connect(dsn))
        result, code = self.store.claim_ceo_tick(self.binding,self.identity,database_url=URL,connect_factory=factory)
        self.assertEqual(code,503); self.assertTrue(result["reconciliation_required"])
        self.assertFalse(result["retry_permitted"])
        actual, code = self.store.read_ceo_worker_status(self.binding,lease=result["lease"],**self.db)
        self.assertEqual(code,200); self.assertEqual(actual["reconciliation"],"owned")
        self.assertEqual(self.scalar("select generation from app_private.charlie_executive_worker_state where binding_id=%s",(self.binding,)),1)
        # Also lose a real committed Admin result acknowledgement. After the
        # normal interrupted epoch, reconcile the saved exact read, never rerun.
        self.expire(); second = self.claim(dict(self.identity,process_nonce=str(uuid.uuid4())))
        item = self.typed_work()
        task_claim, code = self.admin.claim_typed_worker_run(self.binding,item["work_item_id"],worker_lease=second["lease"],expected_version=self.admin.work_version(item),**self.db)
        self.assertEqual(code,200)
        saved, code = self.admin.record_typed_worker_result(self.binding,item["work_item_id"],worker_lease=second["lease"],command_id=task_claim["command_id"],expected_run_id=task_claim["run_claim"],result=self.typed_result(),database_url=URL,connect_factory=factory)
        self.assertEqual(code,503); self.assertFalse(saved["success"])
        self.expire(); third = self.claim(dict(self.identity,process_nonce=str(uuid.uuid4())))
        current = self.admin.get_work_item(self.binding,item["work_item_id"],read_bounded=True,**self.db)[0]["work_item"]
        before = copy.deepcopy(current)
        retained, code = self.admin.reconcile_interrupted_admin_task(self.binding,item["work_item_id"],worker_lease=third["lease"],expected_version=self.admin.work_version(current),**self.db)
        self.assertEqual(code,200); self.assertTrue(retained["historical_result"])
        self.assertFalse(retained["retry_permitted"])
        self.assertEqual(retained["work_item"],before)

    def test_stranded_sending_is_held_without_automatic_resend_and_generic_cannot_claim(self):
        first = self.claim(); queued = self.queue_followup(first,self.prepare_followup(first))
        generic, code = self.store.claim_pending_outbox(database_url=URL,connect_factory=self.connect,owner_chat_id=self.chat)
        self.assertEqual(code,200); self.assertNotIn(queued["outbox_id"],[item["outbox_id"] for item in generic.get("items",[])])
        explicit, code = self.store.claim_pending_outbox(event_types=["private_ceo_follow_up"],**self.db)
        self.assertEqual(code,403); self.assertFalse(explicit["success"])
        self.assertEqual(self.scalar("select status from public.charlie_notification_outbox where outbox_id=%s",(queued["outbox_id"],)),"ceo_pending")
        self.assertEqual(len(self.store.claim_private_ceo_outbox(first["lease"],**self.db)[0]["items"]),1)
        self.expire(); second = self.claim(dict(self.identity,process_nonce=str(uuid.uuid4())))
        result, code = self.store.reconcile_stranded_private_ceo_outbox(second["lease"],**self.db)
        self.assertEqual(code,200)
        self.assertTrue(any(item["status"]=="dead_letter" and item["automatic_resend_allowed"] is False for item in result["items"]))
        self.assertEqual(self.read_followup()["status"],"delivery_uncertain")
        self.assertEqual(self.store.claim_private_ceo_outbox(second["lease"],**self.db)[0]["items"],[])


    def test_exact_supersession_guard_survives_ceo26_and_blocks_synthetic_references(self):
        # Every probe is confined to this owned disposable DB and rolled back
        # together. The eight existing worker cases retain their exact bodies.
        with self.fixture() as connection:
            with connection.transaction(force_rollback=True):
                rows = connection.execute("""select n.nspname,c.relname,t.tgname,t.tgenabled,t.tgtype,
                    pg_catalog.pg_get_triggerdef(t.oid,false),fn.nspname||'.'||p.proname,
                    pg_catalog.pg_get_function_identity_arguments(p.oid),pg_catalog.pg_get_userbyid(p.proowner)
                    from pg_catalog.pg_trigger t join pg_catalog.pg_class c on c.oid=t.tgrelid
                    join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                    join pg_catalog.pg_proc p on p.oid=t.tgfoid
                    join pg_catalog.pg_namespace fn on fn.oid=p.pronamespace
                    where n.nspname='public' and c.relname='charlie_notification_outbox'
                    and not t.tgisinternal order by 1,2,3""").fetchall()
                self.assertEqual(rows, [tuple(SUPERSESSION_TRIGGER_ROW)])
                guard = connection.execute("""select p.prosrc from pg_catalog.pg_proc p
                    join pg_catalog.pg_namespace n on n.oid=p.pronamespace
                    where n.nspname='public' and p.proname='reject_superseded_pig_fact'
                    and pg_catalog.pg_get_function_identity_arguments(p.oid)=''""").fetchall()
                self.assertEqual(len(guard), 1)
                guard_bytes = guard[0][0].encode("utf-8")
                self.assertEqual(len(guard_bytes), SUPERSESSION_GUARD_BODY_BYTES)
                self.assertEqual(hashlib.sha256(guard_bytes).hexdigest(), SUPERSESSION_GUARD_BODY_SHA256)
                suffix = uuid.uuid4().hex
                pig = "PIG-SYNTHETIC-SUPERSEDED-" + suffix
                good, update, old = ("OUT-GUARD-GOOD-"+suffix, "OUT-GUARD-UPDATE-"+suffix, "OUT-GUARD-OLD-"+suffix)
                insert = """insert into public.charlie_notification_outbox
                    (outbox_id,idempotency_key,channel,event_type,payload_json)
                    values (%s,%s,'telegram','synthetic_guard_probe',%s::jsonb)"""
                # DELETE validates OLD, so this row predates its synthetic disposition.
                connection.execute(insert, (old, old, json.dumps({"pig_id":pig})))
                connection.execute("insert into public.litter_cohort_dispositions(pig_id) values (%s)", (pig,))
                safe = {"pig_id":"PIG-UNRELATED-"+uuid.uuid4().hex}
                connection.execute(insert, (good, good, json.dumps(safe)))
                connection.execute("update public.charlie_notification_outbox set payload_json=%s::jsonb where outbox_id=%s", (json.dumps({"safe":True}),good))
                connection.execute("delete from public.charlie_notification_outbox where outbox_id=%s", (good,))
                self.assertFalse(connection.execute("select exists(select 1 from public.charlie_notification_outbox where outbox_id=%s)", (good,)).fetchone()[0])
                message = "new references to a superseded duplicate pig identity are denied"
                denied = "OUT-GUARD-DENIED-"+suffix
                with self.assertRaisesRegex(self.psycopg.errors.RaiseException, message):
                    with connection.transaction():
                        connection.execute(insert, (denied, denied, json.dumps({"pig_id":pig})))
                self.assertFalse(connection.execute("select exists(select 1 from public.charlie_notification_outbox where outbox_id=%s)", (denied,)).fetchone()[0])
                connection.execute(insert, (update, update, json.dumps(safe)))
                with self.assertRaisesRegex(self.psycopg.errors.RaiseException, message):
                    with connection.transaction():
                        connection.execute("update public.charlie_notification_outbox set payload_json=%s::jsonb where outbox_id=%s", (json.dumps({"pig_id":pig}),update))
                self.assertEqual(connection.execute("select payload_json from public.charlie_notification_outbox where outbox_id=%s", (update,)).fetchone()[0], safe)
                with self.assertRaisesRegex(self.psycopg.errors.RaiseException, message):
                    with connection.transaction():
                        connection.execute("delete from public.charlie_notification_outbox where outbox_id=%s", (old,))
                self.assertTrue(connection.execute("select exists(select 1 from public.charlie_notification_outbox where outbox_id=%s)", (old,)).fetchone()[0])


if __name__ == "__main__":
    unittest.main()
