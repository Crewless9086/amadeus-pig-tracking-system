"""Focused source-utility tests with synthetic connections; no live PostgreSQL/TLS."""
import copy
import hashlib
import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from modules.charlie import email_store as email
from modules.charlie import executive_store as store
from modules.charlie import private_briefing as briefing
from modules.charlie import private_executive as executive

NOW=datetime(2026,12,20,12,tzinfo=timezone.utc)
PUBLIC_CA=email.DATABASE_CA
FIELDS={"host":"pooler.example.invalid","dbname":"postgres","user":"synthetic"}
LEASE={"binding_id":"OWNER","service_id":"srv-test","source_revision":"a"*40,
       "instance_id":"srv-test-instance","process_nonce":"11111111-1111-4111-8111-111111111111",
       "lease_id":"22222222-2222-4222-8222-222222222222","generation":1,"policy_scope_sha256":"b"*64}

class Timer:
    instances=[]
    def __init__(self,interval,callback):
        self.interval,self.callback=interval,callback;self.started=self.cancelled=self.joined=False;self.daemon=False
        self.instances.append(self)
    def start(self): self.started=True
    def cancel(self): self.cancelled=True
    def join(self): self.joined=True
    def fire(self): self.callback()

class Connection:
    def __init__(self,bounds=(30000,10000,60000),*,state=None,policy=None):
        self.initial=bounds;self.effective=None;self.sql=[];self.entered=False;self.closed=False;self.cancelled=[]
        self.autocommit=False;self.rollback_count=0;self.fire_bootstrap=False;self.mismatch_pid=False
        self.state,self.policy=state,policy
        self.info=SimpleNamespace(dbname=FIELDS["dbname"],host=FIELDS["host"],
            get_parameters=lambda:{"sslmode":"verify-full","sslrootcert":str(PUBLIC_CA)})
        self.pgconn=SimpleNamespace(ssl_in_use=True)
    def __enter__(self): self.entered=True;return self
    def __exit__(self,*args): self.close()
    def cursor(self): return Cursor(self)
    def rollback(self): self.rollback_count+=1
    def cancel_safe(self,*,timeout): self.cancelled.append(timeout)
    def close(self): self.closed=True

class Cursor:
    def __init__(self,connection): self.connection=connection;self.rows=[]
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def execute(self,query,params=None):
        query=" ".join(query.split()).lower();self.connection.sql.append((query,params))
        if query.startswith("set transaction") or query.startswith("set local"):
            self.rows=[]
        elif "select pg_backend_pid(), current_setting" in query:
            self.rows=[(1234,*[timedelta(milliseconds=value) for value in self.connection.initial])]
        elif query.startswith("select set_config"):
            self.connection.effective=tuple(int(value) for value in params);self.rows=[]
            if self.connection.fire_bootstrap: Timer.instances[-1].fire()
        elif query.startswith("select pg_backend_pid(), extract"):
            self.rows=[(9999 if self.connection.mismatch_pid else 1234,*self.connection.effective)]
        elif query.startswith("select extract(epoch"):
            self.rows=[self.connection.effective]
        elif query.startswith("select row_to_json(s)"):
            self.rows=[(copy.deepcopy(self.connection.state),copy.deepcopy(self.connection.policy),"active")] if self.connection.state is not None else []
        elif query=="select clock_timestamp()": self.rows=[(NOW,)]
        elif query.startswith("select m.message_id"):
            self.rows=[]
        else: raise AssertionError("Unexpected SQL in source-utility test: "+query)
    def fetchone(self): return self.rows.pop(0) if self.rows else None
    def fetchall(self): rows,self.rows=self.rows,[];return rows

class BoundedContextTests(unittest.TestCase):
    def setUp(self): Timer.instances=[]
    @contextmanager
    def utility(self,connection):
        with patch.object(email,"_connection_target",return_value=("synthetic-only",FIELDS,False)), patch.object(email,"_connect",return_value=connection), patch.object(email,"Timer",Timer):
            yield
    def test_default_gmail_rw_first_sql_unchanged(self):
        conn=Connection()
        with self.utility(conn),email.transaction(database_url="synthetic-only") as cursor:
            self.assertIs(cursor.connection,conn);self.assertEqual(conn.sql[0][0],"set transaction read write")
        self.assertTrue(conn.closed)
    def test_default_gmail_ro_first_sql_unchanged(self):
        conn=Connection()
        with self.utility(conn),email.transaction(database_url="synthetic-only",read_only=True): pass
        self.assertEqual(conn.sql[0][0],"set transaction read only")
    def test_rr_is_first_sql_for_new_ro_context(self):
        conn=Connection()
        with self.utility(conn),email.transaction(database_url="synthetic-only",read_only=True,repeatable_read=True): pass
        self.assertEqual(conn.sql[0][0],"set transaction isolation level repeatable read read only")
        self.assertEqual(sum(query.startswith("set transaction") for query,_ in conn.sql),1)
    def test_rr_rw_is_explicit_only(self):
        conn=Connection()
        with self.utility(conn),email.transaction(database_url="synthetic-only",repeatable_read=True): pass
        self.assertEqual(conn.sql[0][0],"set transaction isolation level repeatable read read write")
    def test_invalid_new_flag_refuses_before_target_or_credential_lookup(self):
        for value in (None,0,1,"true",[],{}):
            with self.subTest(value=value),patch.object(email,"_connection_target",side_effect=AssertionError("No credential path")):
                with self.assertRaises(email.GmailError):
                    with email.transaction(repeatable_read=value): pass
    def test_existing_stricter_minima_are_preserved(self):
        conn=Connection((500,200,1000))
        with self.utility(conn),email.transaction(database_url="synthetic-only"):
            self.assertEqual(conn.effective,(500,200,1000))
        self.assertEqual(len([query for query,_ in conn.sql if query.startswith("select set_config")]),1)
    def test_bootstrap_client_timer_covers_until_verification(self):
        conn=Connection()
        with self.utility(conn),email.transaction(database_url="synthetic-only"):
            timer=Timer.instances[-1]
            self.assertEqual(timer.interval,3);self.assertTrue(timer.daemon and timer.started)
            self.assertTrue(timer.cancelled and timer.joined)
            self.assertEqual(conn.effective,(3000,1000,10000))
        self.assertTrue(conn.closed)
    def test_bootstrap_timeout_closes_and_never_yields(self):
        conn=Connection();conn.fire_bootstrap=True;yielded=False
        with self.utility(conn),self.assertRaises(email.GmailError):
            with email.transaction(database_url="synthetic-only"):
                yielded=True
        self.assertFalse(yielded);self.assertEqual(conn.cancelled,[1]);self.assertTrue(conn.closed)
        self.assertTrue(Timer.instances[-1].cancelled and Timer.instances[-1].joined)
    def test_bootstrap_backend_mismatch_closes(self):
        conn=Connection();conn.mismatch_pid=True
        with self.utility(conn),self.assertRaises(email.GmailError):
            with email.transaction(database_url="synthetic-only"): pass
        self.assertTrue(conn.closed)
    def test_consumer_error_still_closes_connection(self):
        conn=Connection()
        with self.utility(conn),self.assertRaisesRegex(RuntimeError,"body"):
            with email.transaction(database_url="synthetic-only"): raise RuntimeError("body")
        self.assertTrue(conn.closed)
    def test_strict_target_keeps_pinned_ca_sni_and_connect_three(self):
        captured={}
        def make(value,**kwargs): captured.update(kwargs);return "synthetic-qualified"
        with patch.object(email,"_database_url",side_effect=lambda value:value),patch("psycopg.conninfo.conninfo_to_dict",return_value=FIELDS),patch("psycopg.conninfo.make_conninfo",side_effect=make):
            target,fields,disposable=email._connection_target("synthetic-only")
        self.assertFalse(disposable);self.assertEqual(captured,{"sslmode":"verify-full","sslrootcert":str(PUBLIC_CA),"connect_timeout":3})
        self.assertEqual(hashlib.sha256(PUBLIC_CA.read_bytes()).hexdigest(),email.DATABASE_CA_SHA256)
    def test_ceo_helper_yields_existing_utility_connection(self):
        conn=Connection()
        with self.utility(conn),patch.object(store,"_connect",side_effect=AssertionError("No plain connect")):
            with store._ceo_bounded_connection("synthetic-only",read_only=True,repeatable_read=True) as actual:
                self.assertIs(actual,conn)
        self.assertTrue(conn.closed);self.assertEqual(conn.sql[0][0],"set transaction isolation level repeatable read read only")
    def test_ceo_helper_invalid_flags_before_utility(self):
        with patch.object(email,"transaction",side_effect=AssertionError("No credentials")):
            for kwargs in ({"read_only":"true"},{"repeatable_read":1}):
                with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):
                    with store._ceo_bounded_connection(**kwargs): pass
    def test_public_defaults_still_refuse_before_connection(self):
        with patch.object(store,"_ceo_bounded_connection",side_effect=AssertionError("No connection")),patch.object(store,"_database_url",side_effect=AssertionError("No credential lookup")):
            self.assertFalse(store.claim_ceo_tick()[0]["success"])
            self.assertFalse(store.heartbeat_ceo_tick()[0]["success"])
            self.assertFalse(store.finish_ceo_tick()[0]["success"])
            self.assertFalse(store.request_ceo_wake()[0]["success"])
            self.assertFalse(store.read_ceo_worker_status()[0]["success"])
            self.assertFalse(store.prepare_ceo_admin_task_descriptor()["allowed"])
    def test_status_uses_ro_bootstrap_without_late_settx(self):
        conn=Connection()
        with self.utility(conn): result,code=store._ceo_store_operation("status","OWNER",database_url="synthetic-only")
        self.assertEqual(code,409);self.assertEqual(conn.sql[0][0],"set transaction read only")
        self.assertEqual(sum(query.startswith("set transaction") for query,_ in conn.sql),1)
        self.assertFalse(any(query.startswith("set local") for query,_ in conn.sql))
    def test_descriptor_uses_rr_ro_bootstrap_without_late_settx(self):
        conn=Connection()
        with self.utility(conn): result=store.prepare_ceo_admin_task_descriptor("OWNER","MSG-"+"A"*20,capability="github_pr_scope_read",resource_id=store._CEO_GITHUB_RESOURCE,arguments={"repository":"Crewless9086/amadeus-pig-tracking-system","pull_request_number":1},database_url="synthetic-only")
        self.assertFalse(result["allowed"]);self.assertEqual(conn.sql[0][0],"set transaction isolation level repeatable read read only")
        self.assertEqual(sum(query.startswith("set transaction") for query,_ in conn.sql),1)
        self.assertFalse(any(query.startswith("set local") for query,_ in conn.sql))
    def policy_state(self):
        scope={"version":"charlie_ceo_scope_v1","binding_id":"OWNER","allowed_capabilities":["charlie.ceo.worker"],"allowed_resource_ids":[store._CEO_GITHUB_RESOURCE],"allowed_goal_ids":[]}
        digest=store._ceo_scope(scope,"OWNER");lease=dict(LEASE,policy_scope_sha256=digest)
        state={"binding_id":"OWNER","worker_key":"charlie-ceo-v1","enabled":True,"activated_at":(NOW-timedelta(days=1)).isoformat(),"policy_id":"POLICY-A","policy_scope_sha256":digest,"expected_service_id":lease["service_id"],"expected_source_revision":lease["source_revision"],"lease_id":lease["lease_id"],"generation":1,"owner_instance_id":lease["instance_id"],"owner_process_nonce":lease["process_nonce"],"lease_until":NOW+timedelta(seconds=120),"cycle_deadline_at":NOW+timedelta(seconds=90)}
        policy={"policy_id":"POLICY-A","capability":"charlie.ceo.worker","enabled":True,"expires_at":None,"scope_json":scope,"authority_tier":"auto","max_actions":0,"max_cost":0,"rollback_required":False,"deterministic_gate_required":True}
        return lease,state,policy
    def test_guard_accepts_stricter_effective_bounds_without_mutating_them(self):
        lease,state,policy=self.policy_state();conn=Connection((500,200,1000),state=state,policy=policy)
        with self.utility(conn),store._ceo_bounded_connection("synthetic-only") as actual:
            start=len(conn.sql)
            with actual.cursor() as cursor: result=store._ceo_command_guard(cursor,lease)
            self.assertEqual(result["policy_id"],"POLICY-A");self.assertEqual(conn.effective,(500,200,1000))
        self.assertFalse(any(query.startswith("set ") or "set_config(" in query for query,_ in conn.sql[start:]))
    def test_guard_denies_unlimited_invalid_or_above_cap_without_mutation(self):
        lease,state,policy=self.policy_state()
        for bounds in ((0,1000,10000),(3001,1000,10000),(3000,1001,10000),(3000,1000,10001),(True,1000,10000),(float("nan"),1000,10000)):
            conn=Connection(state=state,policy=policy)
            with self.subTest(bounds=bounds),self.utility(conn),store._ceo_bounded_connection("synthetic-only") as actual:
                conn.effective=bounds;start=len(conn.sql)
                with actual.cursor() as cursor,self.assertRaisesRegex(ValueError,"ceo_effective_bounds_required"): store._ceo_command_guard(cursor,lease)
                self.assertEqual(len(conn.sql)-start,1)
    def test_status_projection_exposes_canonical_activation(self):
        lease,state,policy=self.policy_state();conn=Connection(state=state,policy=policy)
        with self.utility(conn): result,code=store._ceo_store_operation("status","OWNER",database_url="synthetic-only")
        self.assertEqual(code,200);self.assertEqual(result["worker"]["activated_at"],state["activated_at"])
    def test_hosted_wrapper_reuses_exact_store_helper(self):
        conn=Connection()
        with self.utility(conn),patch.object(briefing,"_connect",side_effect=AssertionError("No plain mission connection")):
            with briefing._ceo_connection({"database_url":"synthetic-only"}) as actual: self.assertIs(actual,conn)
        self.assertEqual(conn.sql[0][0],"set transaction read write")
    def test_admin_context_contains_actual_ceo_lease_through_real_step(self):
        class Guard:
            def remaining_seconds(self): return 90
        lease=copy.deepcopy(LEASE);seen=[]
        plan=executive.build_executive_plan("Read",{"type":"read_admin_work_item","args":{"work_item_id":"AWI-A"}},{},exact_read=True)
        def tool(kind,args,context): seen.append(context);return {"success":True,"summary":"Retained item"},200
        with patch.object(briefing,"_ceo_action_guard",return_value=True),patch.object(executive,"execute_private_tool",tool),patch.object(executive,"private_policy",side_effect=AssertionError("No model env lookup")):
            briefing._ceo_read(None,lease,plan,"CMD-A","read_admin_work_item","charlie_owner:OWNER","a"*64,Guard(),{},"SOURCE-A")
        self.assertEqual(len(seen),1);self.assertEqual(seen[0]["ceo_worker_lease"],lease)
        self.assertEqual(seen[0]["binding_id"],"OWNER")
    def test_only_unique_active_allowed_goal_is_selected(self):
        policy={"scope":{"allowed_goal_ids":["CLOSED","ACTIVE"]}}
        self.assertEqual(briefing._ceo_goal(None,{"goals":[{"goal_id":"ACTIVE"}]},policy),"ACTIVE")
        self.assertIsNone(briefing._ceo_goal(None,{"goals":[{"goal_id":"CLOSED"},{"goal_id":"ACTIVE"}]},policy))
        self.assertIsNone(briefing._ceo_goal("CLOSED",{"goals":[{"goal_id":"ACTIVE"}]},policy))
        self.assertIsNone(briefing._ceo_goal(None,{"goals":[{"goal_id":"UNSCOPED"}]},policy))

if __name__=="__main__": unittest.main(verbosity=2)
