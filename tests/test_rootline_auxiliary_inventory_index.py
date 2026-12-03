"""Full-row auxiliary inventory equivalence on an explicitly disposable database."""
import ast
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import time
import uuid

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
import pytest
from modules.telemetry import rootline_irrigation_execution_store as es

ACTIONS = sorted({"claim_auxiliary_before_on", "mark_auxiliary_active", "record_auxiliary_completed",
    "record_auxiliary_control_pulse_stopped", "contain_auxiliary_device", "record_execution_not_dispatched",
    "record_on_outcome", "record_auxiliary_on_outcome", "claim_auxiliary_dispatch",
    "claim_auxiliary_off_attempt", "record_auxiliary_off_outcome", "record_auxiliary_startup_aborted"})
# Restrict the reference to the original parameterized _load fallback;
# unrelated inventory constants must never become this equivalence oracle.
_LOAD = next(n for n in ast.parse(Path(es.__file__).read_text(encoding="utf-8")).body
             if isinstance(n, ast.FunctionDef) and n.name == "_load")
ORIGINAL, = [n.value for n in ast.walk(_LOAD)
    if isinstance(n, ast.Constant) and isinstance(n.value, str)
    and "jsonb_typeof(review_json->'rootline_execution')" in n.value
    and "%s" in n.value and "order by created_at desc,review_event_id desc" in n.value]
CANDIDATE = es._AUXILIARY_INVENTORY_SQL
DDL = "create index idx_rootline_auxiliary_inventory_created on public.sam_live_stock_conversation_review_events (created_at desc,review_event_id desc) where " + CANDIDATE.split(" where ",1)[1].rsplit(" order by ",1)[0]
NOW = datetime(2026,11,28,8,tzinfo=timezone.utc)


def connect():
    from tests.test_rootline_registry_read_scope import pg_connect
    c = pg_connect()
    c.execute("set statement_timeout='3s'")
    c.execute("set lock_timeout='1s'")
    c.commit()
    return c


@pytest.fixture
def db():
    if not os.environ.get("ROOTLINE_HA_COMMAND_TEST_URL"):
        pytest.skip("explicit disposable PostgreSQL required")
    schema = "rootline_aux69_" + uuid.uuid4().hex
    with connect() as c:
        c.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
        c.execute(sql.SQL("create table {}.sam_live_stock_conversation_review_events (review_event_id text primary key,event_source text,created_at timestamptz,review_json jsonb)").format(sql.Identifier(schema)))
        c.execute(sql.SQL("create index idx_source69 on {}.sam_live_stock_conversation_review_events(event_source,created_at desc,review_event_id)").format(sql.Identifier(schema)))
    class Database:
        def query(self, q): return q.replace("public.", schema+".")
        def add(self, values):
            with connect() as c:
                with c.cursor() as cur:
                    cur.executemany(self.query("insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)"),
                        [(key,"rootline_irrigation_execution",at,Jsonb(body)) for key,at,body in values])
        def selected(self, candidate):
            with connect() as c:
                return c.execute(self.query(CANDIDATE if candidate else ORIGINAL), None if candidate else (es.EVENT_SOURCE,ACTIONS)).fetchall()
        def index(self):
            with connect() as c:
                c.execute(self.query(DDL))
                c.execute(self.query("analyze public.sam_live_stock_conversation_review_events"))
        def reduced(self, candidate):
            database = self
            class Cursor:
                def __init__(self,c): self.c=c
                def __enter__(self): return self
                def __exit__(self,*args): self.c.close()
                def execute(self,q,params=None):
                    assert q == CANDIDATE and params is None
                    self.c.execute(database.query(CANDIDATE if candidate else ORIGINAL), None if candidate else (es.EVENT_SOURCE,ACTIONS))
                def fetchall(self): return self.c.fetchall()
            class Connection:
                def __init__(self,c): self.c=c
                def cursor(self): return Cursor(self.c.cursor())
            with connect() as c:
                try: return ("value",es._load("load_active_auxiliaries",None,connection=Connection(c)))
                except Exception as exc: return ("error",type(exc).__name__)
    try: yield Database()
    finally:
        with connect() as c:
            c.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))


def event(identity, action, **extra):
    return {"execution_id":identity,"action":action,"auxiliary_device_id":"FERTILIZER-INJECTION-CH1",
        "device_id":"100204d497","channel":1,**extra}


def rows(events):
    return [(str(i),NOW+timedelta(seconds=i),{"rootline_execution":value}) for i,value in enumerate(events)]


@pytest.mark.parametrize("bad", [None, [], 4, False, "broken", '{"action":"claim_auxiliary_before_on"}',
    {"action":None}, {"action":True}, {"action":[]}, {"action":12}])
def test_malformed_and_full_payload_parity(db,bad):
    db.add(rows([event("old","claim_auxiliary_before_on"),bad]))
    db.index()
    assert db.selected(False)==db.selected(True)
    assert db.reduced(False)==db.reduced(True)


def test_all_actions_and_older_outstanding_duties_remain(db):
    events=[event("old","claim_auxiliary_before_on"),event("new","claim_auxiliary_before_on"),
        event("new","record_auxiliary_completed",acceptance_mode="command_accepted",shutdown_verified=False)]
    db.add(rows(events));db.index()
    assert db.selected(False)==db.selected(True)
    before=db.reduced(False)
    assert before==db.reduced(True) and before[0]=="value"
    assert {r["execution_id"] for r in before[1]}=={"old","new"}
    db.add([("later",NOW+timedelta(days=1),{"rootline_execution":event("new","record_auxiliary_completed",shutdown_verified=True,
        shutdown_evidence={"authoritative":True,"state":"OFF"})})])
    assert db.reduced(False)==db.reduced(True)
    assert any(r["execution_id"]=="old" for r in db.reduced(True)[1])


def test_fixed_action_set_and_custom_source_fallback(monkeypatch):
    assert es._AUXILIARY_INVENTORY_ACTIONS==frozenset(ACTIONS)
    class Cursor:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def execute(self,q,params=None): self.q,self.params=q,params
        def fetchall(self): return []
    cursor=Cursor()
    class Connection:
        def cursor(self): return cursor
    assert es._load("load_active_auxiliaries",None,connection=Connection())==[]
    assert cursor.q==CANDIDATE and cursor.params is None
    monkeypatch.setattr(es,"EVENT_SOURCE","isolated-owner-test")
    assert es._load("load_active_auxiliaries",None,connection=Connection())==[]
    assert cursor.q==ORIGINAL and cursor.params==("isolated-owner-test",ACTIONS)
    monkeypatch.setattr(es,"EVENT_SOURCE","rootline_irrigation_execution")
    monkeypatch.setattr(es,"_AUXILIARY_INVENTORY_ACTIONS",frozenset())
    assert es._load("load_active_auxiliaries",None,connection=Connection())==[]
    assert cursor.q==ORIGINAL


@pytest.mark.parametrize("other_rows", [0, 186000])
def test_actual_generic_and_custom_plans_preserve_full_rows(db, other_rows):
    # Historical unrelated wide rows make the natural planner choice meaningful.
    db.add([(str(i),NOW-timedelta(seconds=i),{"rootline_execution":event(str(i),"record_eligibility",payload="x"*1000)})
        for i in range(24000)])
    db.add([("live",NOW,{"rootline_execution":event("live","claim_auxiliary_before_on",proof={"nested":[1,2,3]})})])
    with connect() as c:
        for start in range(1, other_rows+1, 10000):
            c.execute(db.query("insert into public.sam_live_stock_conversation_review_events select 'other-'||i,'unrelated_source',%s::timestamptz, jsonb_build_object('detail',repeat(md5(i::text),32)) from generate_series(%s::integer,%s::integer) i"), (NOW,start,min(start+9999,other_rows)))
    before=db.selected(False)
    report={"other_rows":other_rows,"full_rows_equal":True,"plans":{},"milliseconds":{},"limitation":"Local synthetic warmed SQL; excludes live connection/TLS/network transfer. No forced scan setting or timing threshold."}
    with connect() as c:
        tick=time.perf_counter()
        assert c.execute(db.query(ORIGINAL),(es.EVENT_SOURCE,ACTIONS)).fetchall()==before
        report["original_ms"]=(time.perf_counter()-tick)*1000
    db.index()
    with connect() as c:
        report["catalog"] = c.execute("select relname,reltuples,relpages from pg_class where oid in (%s::regclass,%s::regclass)",
            (db.query("public.sam_live_stock_conversation_review_events"),db.query("public.idx_rootline_auxiliary_inventory_created"))).fetchall()
        for mode in ("force_custom_plan","force_generic_plan"):
            c.execute("set plan_cache_mode="+mode)
            parameterized=db.query(ORIGINAL).replace("%s","$1",1).replace("%s","$2",1)
            c.execute("prepare original69(text,text[]) as "+parameterized)
            original_call="execute original69('rootline_irrigation_execution',ARRAY["+",".join("'"+a+"'" for a in ACTIONS)+"]::text[])"
            report.setdefault("original_prepared_plans",{})[mode]=c.execute("explain(format json) "+original_call).fetchone()[0]
            assert c.execute(original_call).fetchall()==before
            c.execute("deallocate original69")
            c.execute("prepare aux69 as "+db.query(CANDIDATE))
            plan=c.execute("explain(format json) execute aux69").fetchone()[0]
            report["plans"][mode]=plan
            if other_rows:
                assert "idx_rootline_auxiliary_inventory_created" in json.dumps(plan)
            tick=time.perf_counter()
            assert c.execute("execute aux69").fetchall()==before
            report["milliseconds"][mode]=(time.perf_counter()-tick)*1000
            c.execute("deallocate aux69")
    assert db.reduced(True)[1][0]["execution_id"]=="live"
    output=os.environ.get("ROOTLINE_INDEX69_REPORT")
    if output:
        path=Path(output)
        values=json.loads(path.read_text()) if path.exists() else []
        path.write_text(json.dumps(values+[report],indent=2),encoding="utf-8")


def test_captured_shutdown_startup_abort_and_nested_proofs_are_unchanged(db):
    capture=json.loads((Path(__file__).parent/"fixtures/rootline_auxiliary_closure_history.json").read_text(encoding="utf-8"))
    history=capture["fertilizer_executions"]
    db.add(rows(history));db.index()
    selected=db.selected(False)
    assert selected==db.selected(True)
    assert db.reduced(False)==db.reduced(True)
    # Exact source rows/proofs survive; this does not reinterpret old terminals.
    assert all(row[0] in history for row in selected)
    assert any(row[0].get("action")=="contain_auxiliary_device" for row in selected)


def test_same_time_ties_missing_action_and_all_twelve_actions_remain(db):
    events=[event("identity-"+a,a,proof={"nested":[False,None,{"untouched":"value"}]}) for a in ACTIONS]
    events.append({"execution_id":"missing-action","proof":{"retain":True}})
    db.add([(str(i),NOW,{"rootline_execution":value}) for i,value in enumerate(events)])
    db.index()
    assert db.selected(False)==db.selected(True)
    assert len(db.selected(True))==len(events)
    assert db.reduced(False)==db.reduced(True)
