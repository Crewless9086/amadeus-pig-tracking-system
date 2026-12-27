"""Shared OFF duty races on the explicitly selected synthetic database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
import json

import pytest

from tests.test_rootline_command_mode_postgres import schema, db, seed, connect, store_module
from tests.test_rootline_command_mode import receipt
from modules.telemetry.rootline_command_acceptance import MODE, digest

pytestmark = pytest.mark.skipif(not os.getenv("ROOTLINE_HA_COMMAND_TEST_URL"), reason="synthetic database required")


def execution():
    at = datetime.now(timezone.utc)-timedelta(hours=1)
    return {"execution_id": "shutdown57-synthetic", "device_id": "100204e9bc", "channel": 1,
        "zone_id": "A12345", "claimed_at": at.isoformat(), "acceptance_mode": MODE,
        "primary_stop_deadline": (at+timedelta(minutes=60)).isoformat(),
        "planned_runtime_seconds": 3600, "state": "stopping"}


def actual_receipt(value, attempt):
    at = datetime.now(timezone.utc)
    result = receipt(value, "OFF", at=at, attempt=attempt)
    result["controller_acceptance"] = {"version": "rootline_controller_command.v1", "accepted": True,
        "status": "controller_accepted", "availability": "online", "device_id": value["device_id"],
        "channel": value["channel"], "state": "OFF", "attempt_id": result["idempotency_key"],
        "issued_at": result["command_attempted_at"], "expires_at": (at+timedelta(seconds=30)).isoformat(),
        "responded_at": result["accepted_at"], "response_digest": "a"*64}
    result["receipt_sha256"] = digest({key: val for key, val in result.items() if key != "receipt_sha256"})
    return result


def test_two_senders_send_one_off_and_reuse_actual_receipt(db):
    value = execution()
    seed([{**value, "action": "claim_before_on"}])
    calls = []
    def send(attempt):
        calls.append(attempt)
        return actual_receipt(value, attempt)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: db("dispatch_controller_off", {"execution": value, "dispatch": send}), range(2)))
    assert len(calls) == 1, results
    assert any(row.get("accepted_unambiguous") is True for row in results)
    assert db("dispatch_controller_off", {"execution": value, "dispatch": send}).get("reused_outcome")
    assert len(calls) == 1


def test_initial_three_then_persistent_five_minute_retry(db):
    value = execution()
    seed([{**value, "action": "claim_before_on"}])
    calls = []
    def fail(attempt):
        calls.append(attempt)
        return {"accepted_unambiguous": False, "provider_command_attempted": True}
    body = {"execution": value, "dispatch": fail}
    for _ in range(4): db("dispatch_controller_off", body)
    assert calls == [1, 2, 3]
    with connect() as connection:
        connection.execute("truncate public.sam_live_stock_conversation_review_events")
    seed([{**value, "action": "claim_before_on"}])
    with connect() as connection:
        for attempt in (1, 2, 3):
            for action in ("claim_off_attempt", "record_off_outcome"):
                row = {"execution_id": value["execution_id"], "attempt": attempt}
                if action == "record_off_outcome":
                    row["outcome"] = {"accepted_unambiguous": False, "provider_command_attempted": True}
                event_id = store_module._event_id(action, row)
                stored = store_module._stored_event_body(action, row, event_id)
                connection.execute("""insert into public.sam_live_stock_conversation_review_events
                    (review_event_id, chatwoot_conversation_id, source_agent, event_source, recommended_action, review_json, created_at)
                    values (%s,%s,'rootline_backend',%s,%s,%s::jsonb,clock_timestamp()-interval '301 seconds')""",
                    (event_id, value["execution_id"], store_module.EVENT_SOURCE, action, json.dumps({"rootline_execution": stored})))
    db("dispatch_controller_off", body)
    db("dispatch_controller_off", body)
    assert calls == [1, 2, 3, 4]


def test_legacy_queue_receipt_does_not_close_retry_duty(db):
    value = execution()
    seed([{**value, "action": "claim_before_on"},
        {"execution_id": value["execution_id"], "action": "claim_off_attempt", "attempt": 1},
        {"execution_id": value["execution_id"], "action": "record_off_outcome", "attempt": 1,
            "outcome": receipt(value, "OFF", at=datetime.now(timezone.utc), attempt=1, controller=False)}])
    calls = []
    def send(attempt):
        calls.append(attempt)
        return actual_receipt(value, attempt)
    result = db("dispatch_controller_off", {"execution": value, "dispatch": send})
    assert calls == [2] and result["accepted_unambiguous"]


def test_newer_output_ownership_fences_old_duty(db):
    value = execution()
    seed([{**value, "action": "claim_before_on"},
        {**value, "execution_id": "newer-owner", "claimed_at": datetime.now(timezone.utc).isoformat(), "action": "claim_before_on"}])
    calls = []
    result = db("dispatch_controller_off", {"execution": value, "dispatch": lambda n: calls.append(n)})
    assert not calls and result["status"] == "shutdown_ownership_retired"


def test_delayed_claim_cannot_send_after_newer_retry_consumed(db, monkeypatch):
    from contextlib import contextmanager
    from threading import Event, current_thread
    from modules.oom_sakkie import bounded_postgres_read as postgres
    value = execution()
    seed([{**value, "action": "claim_before_on"}])
    calls = []
    def fail(attempt):
        calls.append(attempt)
        return {"accepted_unambiguous": False, "provider_command_attempted": True}
    body = {"execution": value, "dispatch": fail}
    for _ in range(3): db("dispatch_controller_off", body)
    original = postgres.connect_bounded_rootline_postgres
    paused, resume = Event(), Event()
    counts = {}
    offset = [301]
    class Cursor:
        def __init__(self, real): self.real = real; self.clock_query = False
        def execute(self, sql, *args):
            self.clock_query = sql.strip() == "select clock_timestamp()"
            self.real.execute(sql, *args)
            return self
        def fetchone(self):
            result = self.real.fetchone()
            return (result[0]+timedelta(seconds=offset[0]),) if self.clock_query else result
        def __getattr__(self, key): return getattr(self.real, key)
    class Connection:
        def __init__(self, real): self.real = real
        @contextmanager
        def cursor(self):
            with self.real.cursor() as cursor: yield Cursor(cursor)
    @contextmanager
    def guarded(**kwargs):
        name = current_thread().name
        counts[name] = counts.get(name, 0)+1
        if name.startswith("delayed-off") and counts[name] == 2:
            paused.set()
            assert resume.wait(10)
        with original(**kwargs) as connection: yield Connection(connection)
    monkeypatch.setattr(postgres, "connect_bounded_rootline_postgres", guarded)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="delayed-off") as pool:
        delayed = pool.submit(db, "dispatch_controller_off", body)
        assert paused.wait(10)
        offset[0] = 602
        try:
            db("dispatch_controller_off", body)
        finally:
            resume.set()
        result = delayed.result(timeout=10)
    assert calls == [1, 2, 3, 5]
    assert result["status"] == "shutdown_attempt_superseded"


@pytest.mark.parametrize("attempted", [False, True, None])
def test_only_proven_adapter_pre_send_failure_retires_without_off_state_gate(db, attempted):
    value = {**execution(), "provider_capacity_permit": "home_assistant:synthetic"}
    now = datetime.now(timezone.utc)
    proof = {"version": "rootline_controller_command.v1", "accepted": False,
        "controller_command_attempted": attempted, "status": "controller_not_sent",
        "state": "ON", "device_id": value["device_id"], "channel": value["channel"],
        "attempt_id": value["execution_id"]+":ON", "issued_at": now.isoformat(),
        "consumed_at": now.isoformat(), "expires_at": (now+timedelta(seconds=30)).isoformat()}
    seed([{**value, "action": "claim_before_on"}, {**value, "action": "record_on_outcome",
        "on_outcome": {"accepted_unambiguous": False, "provider_command_attempted": False,
            "status": "controller_not_sent", "controller_response": proof}}])
    result = db("retire_controller_not_sent", value)
    assert result["success"] is (attempted is False)
    if result["success"]:
        assert result["execution"]["shutdown_verified"] is False
        assert result["execution"]["not_dispatched_verified"] is True
        assert db("load_active", None) is None


def test_proven_no_send_can_rearm_new_execution_without_replaying_old_attempt(db):
    from tests.test_rootline_command_mode import start, ENV
    from modules.telemetry.rootline_timed_control import timed_control_scope
    _, _, memory, _, _ = start(at=datetime.now(timezone.utc))
    claim = next(row for row in memory.rows if row["action"] == "claim_before_on")
    claim["provider_capacity_permit"] = "home_assistant:synthetic"
    now = datetime.now(timezone.utc)
    proof = {"version": "rootline_controller_command.v1", "accepted": False,
        "controller_command_attempted": False, "status": "controller_not_sent", "state": "ON",
        "device_id": claim["device_id"], "channel": claim["channel"], "attempt_id": claim["execution_id"]+":ON",
        "issued_at": now.isoformat(), "consumed_at": now.isoformat(), "expires_at": (now+timedelta(seconds=30)).isoformat()}
    seed([claim, {**claim, "action": "record_on_outcome", "on_outcome": {
        "accepted_unambiguous": False, "provider_command_attempted": False,
        "status": "controller_not_sent", "controller_response": proof}}])
    assert db("retire_controller_not_sent", claim)["success"]
    _, artifact, next_memory, _, _ = start(at=datetime.now(timezone.utc))
    next_claim = next(row for row in next_memory.rows if row["action"] == "claim_before_on")
    assert next_claim["execution_id"] != claim["execution_id"]
    with timed_control_scope(ENV):
        assert db("record_eligibility", artifact)["success"]
        assert db("claim_before_on", next_claim)["created"]
    assert db("load_active", None)["execution_id"] == next_claim["execution_id"]


def test_reconnect_closes_owned_off_before_resuming_eligible_camp_and_next_tick_is_idempotent(db):
    from copy import deepcopy
    from tests.test_rootline_command_mode import start, recover, Transport, ENV, route, inputs
    from modules.telemetry import rootline_execution_runtime as runtime
    from modules.telemetry import rootline_irrigation_coordinator as coordinator
    from modules.telemetry.rootline_execution_authority import build_execution_eligibility
    from modules.telemetry.rootline_timed_control import timed_control_scope
    now = datetime.now(timezone.utc)
    _, _, old, _, _ = start("A12345", at=now-timedelta(hours=3))
    seed(old.rows)
    active = db("load_active", None)
    assert db("mark_stopping", {**active, "state": "stopping", "reason": "owner_requested_stop"})["success"]
    class Persisted:
        @property
        def active(self): return db("load_active", None)
        @property
        def rows(self):
            with connect() as connection:
                return [row[0] for row in connection.execute(
                    "select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events order by created_at,review_event_id")]
    memory = Persisted()
    clock = [now]
    transport = Transport(memory, lambda: clock[0])
    # Reconnected transport must resolve the original stop before a new admission.
    closed = recover(db, transport, clock)
    assert closed["execution"]["reason"] == "owner_requested_stop"
    assert memory.active is None and [row[2] for row in transport.calls] == ["OFF"]
    plan, evidence, _ = inputs(zone="E12345")
    selected = now.astimezone(timezone(timedelta(hours=2))).date().isoformat()
    plan["operating_date"] = selected
    evidence["weather"]["observed_at"] = evidence["tanks"]["observed_at"] = now.isoformat()
    evidence["irrigation"].update(advisor_generated_at=now.isoformat(), advisor_operating_date=selected)
    offline = route(now=now); offline["command_route_ready"] = False
    offline["response_digest"] = digest({k:v for k,v in offline.items() if k != "response_digest"})
    with timed_control_scope(ENV):
        held = build_execution_eligibility(plan=plan, evidence=evidence, controller=offline, now=now)
        assert not held["eligible"] and memory.active is None
        artifact = build_execution_eligibility(plan=plan, evidence=evidence, controller=route(now=now), now=now)
        assert artifact["eligible"]
        assert db("record_eligibility", artifact)["success"]
        output, _, identity = runtime._commissioned_output("E12345", stop_mode="scheduled")
        packet = runtime._timed_mapping_packet(output, identity)
        decision = {"decision_id": "RECOVERED-E", "decision": "Run now", "standing_authority": True,
            "zone_id": "E12345", "runtime_minutes": 120, "runtime_seconds": 7200,
            "execution_id": artifact["execution_id"], "eligibility_id": artifact["eligibility_id"],
            "evidence_generation": artifact["plan_generation"], "assessed_at": now.isoformat(),
            "commissioning_id": identity, "commissioning_generation": 1, "execution_eligibility": artifact}
        decision["decision_sha256"] = coordinator._digest(decision)
        resumed = coordinator.advance_irrigation_execution(decision_id=decision["decision_id"], commissioning_id=identity,
            decision_reader=lambda _: decision, commissioning_reader=lambda _: packet, store=db, transport=transport,
            notify=lambda *args: {}, eligibility_revalidator=lambda _: artifact, now=now, clock=lambda: clock[0])
    assert resumed["status"] == "irrigation_on_command_accepted", resumed
    assert memory.active["zone_id"] == "E12345"
    resumed_id = memory.active["execution_id"]
    clock[0] += timedelta(seconds=60)
    recover(db, transport, clock)
    assert memory.active["execution_id"] == resumed_id
    assert [row[2] for row in transport.calls] == ["OFF", "ON"]
    assert any(row.get("action") == "record_on_outcome" and row.get("execution_id") == resumed_id for row in memory.rows)


# Pure in-memory tests below invoke the actual locked dispatcher/abort, without
# the PostgreSQL fixtures above. The isolated unittest runner selects this class.
from copy import deepcopy
from contextlib import contextmanager
import unittest
from unittest.mock import patch


def offline_borehole_claim(now=None, energy=None, conditions=None):
    from modules.telemetry import rootline_command_acceptance as ca
    from modules.telemetry.rootline_borehole_commissioning import build_borehole_runtime_eligibility
    from tests.test_rootline_command_mode import route, ENV
    at=now or datetime.now(timezone.utc)-timedelta(minutes=10)
    with ca.scope(ENV):
        value=build_borehole_runtime_eligibility(need={"eligible":True},baseline={"current":True,
            "stop_mode":"conditions","registry_generation":3,"baseline_sha256":"b"*64,
            "maximum_routine_runtime_seconds":0,"native_fail_stop_seconds":0},
            authority={"inside_standing_authority":True},provider={"command_route":route("1002851416",now=at)},
            interlocks={},energy=energy or {"eligible":True},requested_seconds=None,now=at,
            conditions=conditions or {"start_eligible":True,"event_id":"ROOTLINE-EXEC-"+"C"*32})
    assert value["eligible"] and value["operation"]=="command_on",value
    value.update(state="claimed",claimed_at=at.isoformat(),on_attempts=0,off_attempts=0,
        primary_stop_deadline=None,native_fail_stop_deadline=None)
    return store_module._stored_event_body("claim_borehole_before_on",value,
        store_module._event_id("claim_borehole_before_on",value))


class OfflineBoreholeLedger:
    def __init__(self, rows):
        self.rows=deepcopy(rows);self.locked=[];self.connections=0;self.closed=0
        self.phase_hook=None;self.fail_terminal=False;self.events=[]
    @contextmanager
    def connect(self, **kwargs):
        assert kwargs.get("read_only") is False
        self.connections+=1
        if self.phase_hook:self.phase_hook(self)
        before=deepcopy(self.rows)
        ledger=self
        class Cursor:
            answer=None
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def execute(self,sql,args=None):
                ledger.events.append(("sql",sql.strip(),args))
                if sql.strip()=="select pg_advisory_xact_lock(%s)":ledger.locked.append(args[0]);self.answer=None
                elif "'record_borehole_eligibility'" in sql:self.answer=(deepcopy(ledger.eligibility),)
                elif sql.strip().startswith("insert into public.sam_live_stock_conversation_review_events"):
                    ledger.rows.append(json.loads(args[-1])["rootline_execution"]);self.rowcount=1;self.answer=None
                elif sql.strip().startswith("select exists("):self.answer=(False,)
                elif sql.strip()=="select clock_timestamp()":self.answer=(datetime.now(timezone.utc),)
                elif sql.strip().startswith("select max(created_at)"):self.answer=(datetime.now(timezone.utc)-timedelta(minutes=6),)
                else:raise AssertionError("unexpected fake SQL")
            def fetchone(self):return self.answer
        class Connection:
            def cursor(self):return Cursor()
        try:yield Connection()
        except BaseException:
            self.rows=before
            raise
        finally:self.locked=[];self.closed+=1
    def read_rows(self,cursor,identity):
        assert self.locked==[1874320911,1874320912]
        return deepcopy([r for r in self.rows if r.get("execution_id")==identity])
    def insert(self,cursor,action,body):
        assert self.locked==[1874320911,1874320912]
        if self.fail_terminal and action=="record_borehole_aborted":raise RuntimeError("synthetic terminal persistence loss")
        event=store_module._event_id(action,body)
        if any(r.get("event_id")==event for r in self.rows):return {"success":True,"created":False,"event_id":event}
        self.rows.append(store_module._stored_event_body(action,deepcopy(body),event))
        return {"success":True,"created":True,"event_id":event}
    @contextmanager
    def installed(self):
        from modules.oom_sakkie import bounded_postgres_read as pg
        with patch.object(pg,"connect_bounded_rootline_postgres",self.connect),patch.object(store_module,"_managed_edge_rows",self.read_rows),patch.object(store_module,"_insert_managed_event",self.insert):yield self
    def seed_off(self,claim,attempt,outcome=None):
        body={"execution_id":claim["execution_id"],"attempt":attempt}
        action="claim_borehole_off_attempt"
        self.rows.append(store_module._stored_event_body(action,body,store_module._event_id(action,body)))
        if outcome is not None:
            action="record_borehole_off_outcome";body={**body,"outcome":outcome}
            self.rows.append(store_module._stored_event_body(action,body,store_module._event_id(action,body)))
    def call(self,action,body):
        from modules.telemetry.rootline_controller_shutdown import dispatch_owned_off
        if action=="load_active_borehole":return store_module._active_borehole(deepcopy(self.rows))
        if action=="load_borehole_off_attempts":return [deepcopy(r) for r in self.rows if r.get("execution_id")==body and r.get("action")=="record_borehole_off_outcome"]
        if action=="dispatch_controller_off":return dispatch_owned_off(body)
        if action=="record_borehole_aborted":return store_module._record_borehole_aborted(body)
        if action=="record_borehole_completed":return store_module._guarded_managed_transition(action,body)
        if action=="claim_borehole_before_on":
            event=store_module._event_id(action,body)
            if any(r.get("event_id")==event for r in self.rows):return {"success":True,"created":False,"status":"execution_replay"}
            if store_module._active_borehole(self.rows):return {"success":True,"created":False,"status":"material_load_active"}
            self.rows.append(store_module._stored_event_body(action,deepcopy(body),event));return {"success":True,"created":True}
        if action=="dispatch_borehole_on_edge":
            saved={k:v for k,v in body.items() if k!="dispatch"};event=store_module._event_id("claim_borehole_dispatch",saved)
            if any(r.get("event_id")==event for r in self.rows):return {"accepted_unambiguous":False,"provider_command_attempted":False}
            self.rows.append(store_module._stored_event_body("claim_borehole_dispatch",saved,event));return body["dispatch"]()
        if action in {"record_borehole_on_outcome","mark_borehole_active"}:
            self.rows.append(store_module._stored_event_body(action,deepcopy(body),store_module._event_id(action,body)));return {"success":True,"created":True}
        if action=="contain_borehole":
            self.rows.append({**deepcopy(body),"action":action});return {"success":True,"created":True}
        if action in {"load_active_auxiliaries","load_auxiliary_executions"}:return []
        if action.startswith("load_"):return None
        if action.startswith("record_"):return {"success":True,"created":False}
        raise AssertionError(action)


class OfflineBoreholeShutdownTests(unittest.TestCase):
    def setUp(self):
        from modules.telemetry import rootline_command_acceptance as ca
        from tests.test_rootline_command_mode import ENV
        self.scope=ca.scope(ENV);self.scope.__enter__()
    def tearDown(self):self.scope.__exit__(None,None,None)
    def dispatch(self,ledger,claim,sends):
        from modules.telemetry.rootline_controller_shutdown import dispatch_owned_off
        with ledger.installed():
            return dispatch_owned_off({"execution":claim,"dispatch":lambda n:sends.append(n) or {
                "accepted_unambiguous":False,"provider_command_attempted":True}})
    def test_actual_durable_three_slots_exhaust_across_restart_missing_outcomes(self):
        claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);sends=[]
        self.assertEqual([self.dispatch(ledger,claim,sends)["provider_command_attempted"] for _ in range(3)],[True]*3)
        self.assertEqual(sends,[1,2,3]);before=deepcopy(ledger.rows)
        for _ in range(4):self.assertEqual(self.dispatch(ledger,claim,sends)["status"],"shutdown_startup_observation_required")
        self.assertEqual(ledger.rows,before);self.assertEqual(sends,[1,2,3])
        pending=OfflineBoreholeLedger([claim]);[pending.seed_off(claim,n) for n in (1,2,3)]
        self.assertEqual(self.dispatch(pending,claim,sends)["status"],"shutdown_startup_observation_required")
        self.assertEqual(sends,[1,2,3]);self.assertEqual(pending.connections,pending.closed)
    def test_actual_551_claims_359_outcomes_remain_consumed(self):
        claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);sends=[]
        for n in range(1,552):ledger.seed_off(claim,n,{"accepted_unambiguous":False} if n<=359 else None)
        before=deepcopy(ledger.rows)
        self.assertEqual(self.dispatch(ledger,claim,sends)["status"],"shutdown_startup_observation_required")
        self.assertEqual(sends,[]);self.assertEqual(ledger.rows,before)
        self.assertEqual(sum(r.get("action")=="claim_borehole_off_attempt" for r in ledger.rows),551)
        self.assertEqual(sum(r.get("action")=="record_borehole_off_outcome" for r in ledger.rows),359)
    def test_actual_second_lock_rechecks_preupgrade_slot_and_duplicate(self):
        for fault in ("high","duplicate"):
            with self.subTest(fault=fault):
                claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);sends=[]
                def hook(current):
                    if current.connections==2:current.seed_off(claim,4 if fault=="high" else 1)
                ledger.phase_hook=hook
                result=self.dispatch(ledger,claim,sends)
                self.assertFalse(result["provider_command_attempted"]);self.assertEqual(sends,[])
    def test_actual_third_reservation_may_send_once(self):
        claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);sends=[]
        ledger.seed_off(claim,1,{"accepted_unambiguous":False});ledger.seed_off(claim,2,{"accepted_unambiguous":False})
        self.assertTrue(self.dispatch(ledger,claim,sends)["provider_command_attempted"])
        self.assertEqual(sends,[3]);self.assertFalse(self.dispatch(ledger,claim,sends)["provider_command_attempted"])
    def test_actual_malformed_duplicate_and_hole_slots_fail_closed(self):
        for ordinal in (True,"1",None,0,-1):
            with self.subTest(ordinal=ordinal):
                claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);ledger.rows.append({"execution_id":claim["execution_id"],"action":"claim_borehole_off_attempt","attempt":ordinal});sends=[]
                self.assertFalse(self.dispatch(ledger,claim,sends)["provider_command_attempted"]);self.assertEqual(sends,[])
        for ordinals in ((3,),(1,1),(8,)):
            with self.subTest(ordinals=ordinals):
                claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);[ledger.seed_off(claim,n) for n in ordinals];sends=[]
                self.assertFalse(self.dispatch(ledger,claim,sends)["provider_command_attempted"]);self.assertEqual(sends,[])
    def test_actual_canonical_claim_and_caller_state_are_independent(self):
        for fault in ("duplicate","digest","event","immutable"):
            with self.subTest(fault=fault):
                claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);caller=deepcopy(claim);sends=[]
                if fault=="duplicate":ledger.rows.append(deepcopy(claim))
                if fault=="digest":ledger.rows[0]["eligibility_sha256"]="f"*64
                if fault=="event":ledger.rows[0]["event_id"]="ROOTLINE-EXEC-"+"F"*32
                if fault=="immutable":caller["baseline_sha256"]="f"*64
                self.assertEqual(self.dispatch(ledger,caller,sends)["status"],"shutdown_ownership_retired");self.assertEqual(sends,[])
        claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);[ledger.seed_off(claim,n) for n in (1,2,3)];sends=[]
        self.assertFalse(self.dispatch(ledger,{**claim,"state":"Active"},sends)["provider_command_attempted"]);self.assertEqual(sends,[])
    def test_actual_trusted_off_reuse_precedes_cap(self):
        claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);sends=[]
        for n in range(1,552):ledger.seed_off(claim,n,actual_receipt(claim,n) if n==2 else {"accepted_unambiguous":False})
        self.assertEqual(self.dispatch(ledger,claim,sends)["reused_outcome"],next(r["outcome"] for r in ledger.rows if r.get("action")=="record_borehole_off_outcome" and r["attempt"]==2));self.assertEqual(sends,[])
    def test_actual_other_device_and_mature_active_keep_existing_retry(self):
        for mature in (False,True):
            with self.subTest(mature=mature):
                if mature:
                    original=offline_borehole_claim();on=receipt(original,"ON",at=datetime.fromisoformat(original["claimed_at"]))
                    body={k:v for k,v in original.items() if k not in {"action","event_id"}}
                    active={**body,"state":"Active","on_attempts":1,"command_on_receipt":on}
                    active=store_module._stored_event_body("mark_borehole_active",active,store_module._event_id("mark_borehole_active",active))
                    dispatch=store_module._stored_event_body("claim_borehole_dispatch",body,store_module._event_id("claim_borehole_dispatch",body))
                    ledger=OfflineBoreholeLedger([original,dispatch,{**body,"action":"record_borehole_on_outcome","on_outcome":on},active]);claim=active;prefix="borehole_"
                else:
                    claim=execution();ledger=OfflineBoreholeLedger([{**claim,"action":"claim_before_on"}]);prefix=""
                for n in (1,2,3):ledger.rows.append({"execution_id":claim["execution_id"],"action":f"claim_{prefix}off_attempt","attempt":n});ledger.rows.append({"execution_id":claim["execution_id"],"action":f"record_{prefix}off_outcome","attempt":n,"outcome":{"accepted_unambiguous":False}})
                sends=[];self.assertTrue(self.dispatch(ledger,claim,sends)["provider_command_attempted"]);self.assertEqual(sends,[4])
    def test_actual_abort_requires_original_fence_new_locked_off_and_survives_duplicate(self):
        from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
        from tests.test_rootline_home_assistant import cloud_borehole_route
        claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);ledger.seed_off(claim,1)
        cached=output_evidence_from_snapshot(cloud_borehole_route(now=datetime.now(timezone.utc)-timedelta(seconds=1)),device_id="1002851416",channel=1)
        with ledger.installed():
            stale=store_module._record_borehole_aborted({**claim,"read_final_off":lambda:cached})
            self.assertFalse(stale["success"])
            observed=[]
            def read():
                self.assertEqual(ledger.locked,[1874320911,1874320912])
                proof=output_evidence_from_snapshot(cloud_borehole_route(),device_id="1002851416",channel=1);observed.append(proof);return proof
            result=store_module._record_borehole_aborted({**claim,"read_final_off":read})
            self.assertTrue(result["success"]);self.assertTrue(result["created"])
            self.assertEqual(result["execution"]["provider_final_off_evidence"]["retrieved_at"],observed[0]["retrieved_at"])
            before=deepcopy(ledger.rows)
            again=store_module._record_borehole_aborted({**claim,"read_final_off":lambda:self.fail("duplicate must not reread")})
            self.assertFalse(again["created"]);self.assertEqual(ledger.rows,before)
            self.assertIsNone(store_module._active_borehole(ledger.rows))
            self.assertTrue(store_module._verified_borehole_abort(result["execution"],ledger.rows))
            self.assertFalse(result["execution"]["objective_satisfied"])
    def test_actual_abort_rejects_unknown_contradiction_or_wrong_identity(self):
        for fault in ("unknown","on","not_authoritative","wrong_device","bool_channel","future","cached","wrong_execution"):
            with self.subTest(fault=fault):
                claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);ledger.seed_off(claim,1)
                def read():
                    at=datetime.now(timezone.utc)
                    p={"authoritative":True,"state":"OFF","device_id":"1002851416","channel":1,"evidence_id":"a"*64,"retrieved_at":at.isoformat()}
                    if fault=="unknown":p["state"]="Unknown"
                    if fault=="on":p["state"]="ON"
                    if fault=="not_authoritative":p["authoritative"]=False
                    if fault=="wrong_device":p["device_id"]="other"
                    if fault=="bool_channel":p["channel"]=True
                    if fault=="future":p["retrieved_at"]=(at+timedelta(seconds=1)).isoformat()
                    if fault=="cached":p["retrieved_at"]=(at-timedelta(seconds=1)).isoformat()
                    if fault=="wrong_execution":p["execution_id"]="other"
                    return p
                with ledger.installed():result=store_module._record_borehole_aborted({**claim,"read_final_off":read})
                self.assertFalse(result["success"]);self.assertIsNotNone(store_module._active_borehole(ledger.rows))
    def test_actual_abort_persistence_loss_preserves_claim_and_allows_only_proof_recheck(self):
        from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
        from tests.test_rootline_home_assistant import cloud_borehole_route
        claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);ledger.seed_off(claim,1);before=deepcopy(ledger.rows)
        def read():return output_evidence_from_snapshot(cloud_borehole_route(),device_id="1002851416",channel=1)
        ledger.fail_terminal=True
        with ledger.installed(),self.assertRaisesRegex(RuntimeError,"persistence"):store_module._record_borehole_aborted({**claim,"read_final_off":read})
        self.assertEqual(ledger.rows,before);ledger.fail_terminal=False
        with ledger.installed():self.assertTrue(store_module._record_borehole_aborted({**claim,"read_final_off":read})["success"])

    def test_actual_malformed_active_or_adoption_never_bypasses_startup_budget(self):
        for action in ("mark_borehole_active","adopt_borehole_observed_on"):
            for fault in ("device","channel","execution","receipt","event"):
                with self.subTest(action=action,fault=fault):
                    claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);[ledger.seed_off(claim,n) for n in (1,2,3)]
                    body={**claim,"action":action,"state":"Active","on_attempts":1}
                    if fault=="device":body["device_id"]="other"
                    if fault=="channel":body["channel"]=2
                    if fault=="execution":body["execution_id"]="other"
                    if fault=="receipt":body["command_on_receipt"]={"accepted_unambiguous":True}
                    if fault=="event":body["event_id"]="bad"
                    ledger.rows.insert(1,body);sends=[]
                    self.assertFalse(self.dispatch(ledger,claim,sends)["provider_command_attempted"]);self.assertEqual(sends,[])
    def test_actual_second_phase_malformed_ordinals_never_send(self):
        for ordinal in (True,"bad",None,-1):
            with self.subTest(ordinal=ordinal):
                claim=offline_borehole_claim();ledger=OfflineBoreholeLedger([claim]);sends=[]
                def hook(current):
                    if current.connections==2:current.rows.append({"execution_id":claim["execution_id"],"action":"claim_borehole_off_attempt","attempt":ordinal})
                ledger.phase_hook=hook
                self.assertFalse(self.dispatch(ledger,claim,sends)["provider_command_attempted"]);self.assertEqual(sends,[])
    def test_actual_locked_claim_requires_same_fresh_normalized_off(self):
        from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
        from modules.telemetry import rootline_owner_controls as owners
        from tests.test_rootline_home_assistant import cloud_borehole_route
        for fault in ("unknown","on","stale","future","binding","digest","valid"):
            with self.subTest(fault=fault):
                eligibility=offline_borehole_claim(now=datetime.now(timezone.utc)-timedelta(seconds=2))
                stamp=datetime.now(timezone.utc)-timedelta(seconds=31) if fault=="stale" else datetime.now(timezone.utc)
                proof=output_evidence_from_snapshot(cloud_borehole_route(now=stamp),device_id="1002851416",channel=1)
                if fault=="unknown":proof.update(authoritative=False,state="Unknown")
                if fault=="on":proof["state"]="ON"
                if fault=="future":proof["retrieved_at"]=(datetime.now(timezone.utc)+timedelta(seconds=1)).isoformat()
                if fault=="binding":proof["device_id"]="other"
                if fault=="digest":proof["evidence_id"]="0"*64
                claim={**eligibility,"claimed_at":datetime.now(timezone.utc).isoformat(),"claim_provider_evidence":{**proof,"execution_id":eligibility["execution_id"]}}
                ledger=OfflineBoreholeLedger([]);ledger.eligibility=eligibility
                with ledger.installed(),patch.object(store_module,"_borehole_state_rows",lambda cursor:[]),patch.object(store_module,"_current_borehole_conditions_match",return_value=True),patch.object(owners,"bind_owner_start",return_value=True):
                    result=store_module._claim_borehole_material_load(claim)
                if fault=="valid":self.assertTrue(result["created"])
                else:self.assertEqual(result["status"],"borehole_current_observation_unproven");self.assertEqual(ledger.rows,[])
                self.assertEqual(ledger.connections,ledger.closed)

    def test_actual_legacy_active_and_adopted_energy_stop_keep_safety_off(self):
        from tests.test_rootline_borehole_external_off import active
        from tests.test_rootline_command_mode import route
        from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
        for adopted in (False,True):
            with self.subTest(adopted=adopted):
                body=active()
                if adopted:
                    body.update(execution_origin="ha_reported_external_on",original_start_at=None,provider_start_evidence=None,
                        on_attempts=0,command_on_receipt=None,command_adoption_evidence=output_evidence_from_snapshot(
                            route("1002851416",now=datetime.fromisoformat(body["claimed_at"]),reported="ON"),device_id="1002851416",channel=1))
                row=store_module._stored_event_body("mark_borehole_active",body,store_module._event_id("mark_borehole_active",body))
                ledger=OfflineBoreholeLedger([row])
                for n in (1,2,3):ledger.seed_off(row,n,{"accepted_unambiguous":False})
                caller={**row,"stop_reason":"energy_stop","stop_trigger":{"reason":"fresh_low_battery"},"stop_requested":True}
                sends=[];result=self.dispatch(ledger,caller,sends)
                self.assertTrue(result["provider_command_attempted"]);self.assertEqual(sends,[4])

    def test_actual_canonical_active_safety_off_ignores_transaction_start_row_order(self):
        original=offline_borehole_claim();on=receipt(original,"ON",at=datetime.fromisoformat(original["claimed_at"]))
        body={k:v for k,v in original.items() if k not in {"action","event_id"}}
        active={**body,"state":"Active","on_attempts":1,"command_on_receipt":on}
        active=store_module._stored_event_body("mark_borehole_active",active,store_module._event_id("mark_borehole_active",active))
        dispatch=store_module._stored_event_body("claim_borehole_dispatch",body,store_module._event_id("claim_borehole_dispatch",body))
        ledger=OfflineBoreholeLedger([original])
        for n in (1,2,3):ledger.seed_off(original,n,{"accepted_unambiguous":False})
        # The normal SQL order is created_at/event ID. A waiting transaction's
        # start timestamp is not proof that its OFF fence preceded Active.
        ledger.rows.extend([dispatch,{**body,"action":"record_borehole_on_outcome","on_outcome":on},active])
        sends=[];result=self.dispatch(ledger,{**active,"stop_reason":"energy_stop"},sends)
        self.assertTrue(result["provider_command_attempted"]);self.assertEqual(sends,[4])
