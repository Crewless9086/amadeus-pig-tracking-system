"""Real canonical SQL against one explicitly selected synthetic loopback database."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib
import os
from pathlib import Path
from urllib.parse import urlparse
import uuid

import pytest
import psycopg

from tests.test_rootline_command_mode import start, receipt, route, ENV
from modules.telemetry import rootline_command_acceptance as ca
from modules.telemetry.rootline_timed_control import timed_control_scope

NOW=datetime.now(timezone.utc)-timedelta(hours=3)
store_module=importlib.import_module("modules.telemetry.rootline_irrigation_execution_store")
URL=os.getenv("ROOTLINE_HA_COMMAND_TEST_URL","")
pytestmark=pytest.mark.skipif(not URL,reason="explicit command-mode synthetic database required")


def connect():
    parsed=urlparse(URL)
    assert parsed.hostname=="127.0.0.1" and parsed.port==55485 and parsed.path=="/rootline_ha_command_mode_test"
    assert parsed.username=="postgres"
    return psycopg.connect(URL,connect_timeout=5)


@pytest.fixture(scope="module",autouse=True)
def schema():
    if not URL:
        yield;return
    root=Path(__file__).resolve().parents[1]/"supabase/migrations"
    with connect() as c:
        c.execute("create schema if not exists app_private")
        c.execute("create table if not exists app_private.migration_log(migration_id text primary key, description text not null)")
        for name in ("202607070001_create_sam_live_stock_conversation_review_events.sql",
                     "202605210005_create_telemetry_power_tables.sql","202605230001_create_irrigation_tables.sql",
                     "202608050001_harden_irrigation_events_history.sql",
                     "20261101150806_extend_rootline_a_irrigation_history.sql",
                     "20261115090517_extend_rootline_e_irrigation_history.sql",
                     "202608150009_create_rootline_water_credit_lifecycle.sql"):
            c.execute((root/name).read_text(encoding="utf-8"))
        for zone in ("A12345","B12345","C12345","E12345"):
            c.execute("insert into public.irrigation_zones(zone_id,zone_name) values(%s,%s) on conflict do nothing",(zone,zone))
    yield


@pytest.fixture
def db(monkeypatch):
    with connect() as c:
        c.execute("truncate public.sam_live_stock_conversation_review_events, public.irrigation_events")
    monkeypatch.setenv("DATABASE_URL",URL)
    return store_module.rootline_irrigation_execution_store


def seed(rows):
    with connect() as c, c.cursor() as cursor:
        for row in rows:
            store_module._insert_managed_event(cursor,row["action"],{k:v for k,v in row.items() if k!="action"})
            c.commit()  # Match the production lifecycle's separately committed edges.


def test_camp_confirmation_is_single_durable_transition_and_stop_fenced(db):
    from concurrent.futures import ThreadPoolExecutor
    from modules.telemetry.rootline_camp_confirmation import confirmation, confirmed
    from tests.test_rootline_camp_confirmation import observation
    at = datetime.now(timezone.utc)-timedelta(seconds=20)
    _, _, memory, _, _ = start(at=at, confirm=True)
    for row in memory.rows:
        if row.get("action") == "mark_active":
            row.pop("controller_confirmation", None)
    seed(memory.rows)
    pending = db("load_active", None)
    assert pending and not ca.active_command(pending)
    checked = datetime.now(timezone.utc)
    future = checked+timedelta(minutes=1)
    future_proof = confirmation(pending, observation(pending, "ON", future), now=future)
    assert db("confirm_irrigation_controller", {**pending,"controller_confirmation":future_proof})["success"] is False
    proof = confirmation(pending, observation(pending, "ON", checked), now=checked)
    candidate = {**pending, "controller_confirmation":proof}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _:db("confirm_irrigation_controller", candidate), range(2)))
    assert sum(row["created"] for row in results) == 1, results
    assert all(row["success"] for row in results)
    loaded = db("load_active", None)
    assert confirmed(loaded) and ca.active_command(loaded)
    assert db("mark_stopping", {**loaded,"state":"stopping","reason":"controller_reported_off"})["success"]
    assert db("confirm_irrigation_controller", candidate)["success"] is False
    assert db("load_active", None)["state"] == "stopping"


def test_two_camp_supervisors_reuse_one_off_and_close_pending_duty(db):
    from concurrent.futures import ThreadPoolExecutor
    from modules.telemetry.rootline_irrigation_coordinator import advance_irrigation_execution
    from tests.test_rootline_camp_confirmation import observation
    at = datetime.now(timezone.utc)-timedelta(seconds=20)
    _, _, memory, _, _ = start(at=at, confirm=False)
    original = memory.active
    seed(memory.rows)
    calls = []
    class Transport:
        def read_output_state(self, **kwargs):
            return observation(original, "OFF", datetime.now(timezone.utc))
        def set_state(self, **kwargs):
            assert kwargs["state"] == "OFF"
            calls.append(kwargs)
            return receipt(original, "OFF", at=datetime.now(timezone.utc), attempt=int(kwargs["idempotency_key"].rsplit(":",1)[1]))
    def supervise(_):
        return advance_irrigation_execution(decision_id="",commissioning_id="",decision_reader=lambda _:None,
            commissioning_reader=lambda _:None,store=db,transport=Transport(),notify=lambda *args:{},
            now=datetime.now(timezone.utc),active_only=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(supervise, range(2)))
    assert len(calls) == 1, results
    assert db("load_active", None) is None
    with connect() as connection:
        rows = [row[0] for row in connection.execute("select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events").fetchall()]
    terminals = [row for row in rows if row.get("action") == "record_completed"]
    assert len(terminals) == 1
    assert terminals[0]["commanded_runtime_seconds"] == 0
    assert not ca.program_completed(terminals[0])
    assert not ca.active_irrigation_duty(rows, now=datetime.now(timezone.utc))


def test_real_terminal_and_typed_history_keep_command_and_water_separate(db):
    _,artifact,memory,transport,clock=start(at=NOW)
    original=deepcopy(memory.active)
    seed(memory.rows)
    assert db("load_active",None)["execution_id"]==original["execution_id"]
    off=receipt(original,"OFF",at=NOW+timedelta(seconds=7200))
    assert db("mark_stopping",{**original,"state":"stopping","reason":"primary_deadline_reached"})["success"]
    assert db("claim_off_attempt",{"execution_id":original["execution_id"],"attempt":1})["created"]
    assert db("record_off_outcome",{"execution_id":original["execution_id"],"attempt":1,"outcome":off})["success"]
    terminal=ca.terminal(original,off,now=NOW+timedelta(seconds=7200),reason="primary_deadline_reached")
    terminal.update(command_program_completed=True,command_job_completed=True,job_completed=False)
    result=db("record_completed",terminal)
    assert result["success"] and result["history_event_created"],result
    assert db("load_active",None) is None
    assert db("record_completed",terminal)["created"] is False
    from modules.telemetry.rootline_irrigation_history import read_canonical_irrigation_history
    history=read_canonical_irrigation_history(connect=connect,now=datetime.now(timezone.utc))
    assert history["status"]=="Available",history
    events=history["zones"]["B12345"]["events"]
    completed=[row for row in events if row["command_job_completed"]]
    assert len(completed)==1,events
    assert completed[0]["qualifies_as_completed_watering"] is False
    assert history["zones"]["B12345"]["verified_completed_days"]==[]
    assert not history["zones"]["B12345"].get("incomplete_parent_job")
    assert completed[0]["operating_date"]==original["operating_date"]


def test_terminal_rejects_missing_or_other_claim_receipt(db):
    _,_,memory,_,_=start(at=NOW);original=memory.active;seed(memory.rows)
    off=receipt(original,"OFF",at=NOW+timedelta(seconds=7200))
    terminal=ca.terminal(original,off,now=NOW+timedelta(seconds=7200))
    with pytest.raises(ValueError,match="command_terminal_receipt_unproven"):
        db("record_completed",terminal)
    assert db("load_active",None) is not None


def test_auxiliary_accepted_off_releases_existing_sql_latch(db):
    original={"execution_id":"HA-MIX-"+uuid.uuid4().hex,"acceptance_mode":ca.MODE,
        "device_id":"100204d497","channel":2,"auxiliary_device_id":"FERTILIZER-MIXER-CH2",
        "device_type":"fertilizer_mixer","claimed_at":NOW.isoformat(),
        "primary_stop_deadline":(NOW+timedelta(seconds=600)).isoformat(),
        "maximum_duration_seconds":600,"state":"claimed","on_attempts":0,"off_attempts":0}
    on=receipt(original,"ON",at=NOW)
    active={**original,"state":"Active","on_attempts":1,"command_on_receipt":on}
    seed([{**original,"action":"claim_auxiliary_before_on"},
        {**original,"action":"dispatch_auxiliary_on_edge"},
        {**original,"action":"record_auxiliary_on_outcome","on_outcome":on},
        {**active,"action":"mark_auxiliary_active"}])
    off=receipt(active,"OFF",at=NOW+timedelta(seconds=600))
    outcome=db("dispatch_auxiliary_off_edge",{"execution_id":active["execution_id"],"attempt":1,"dispatch":lambda:off})
    assert outcome["accepted_unambiguous"],outcome
    terminal=ca.terminal(active,off,now=NOW+timedelta(seconds=600),reason="primary_deadline_reached")
    terminal.update(command_program_completed=True,command_accounted_mixing_seconds=600)
    result=db("record_auxiliary_completed",terminal)
    assert result["success"],result
    assert db("load_active_auxiliary","FERTILIZER-MIXER-CH2") is None
    replay=db("dispatch_auxiliary_off_edge",{"execution_id":active["execution_id"],"attempt":2,"dispatch":lambda:pytest.fail("retired sender")})
    assert replay["provider_command_attempted"] is False


def test_adopted_borehole_restart_off_uses_no_invented_on_credit(db):
    from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
    from modules.telemetry.rootline_borehole_commissioning import advance_borehole_execution
    adopted={"execution_id":"HA-ADOPT-"+uuid.uuid4().hex,"acceptance_mode":ca.MODE,
        "contract_version":"rootline_borehole_runtime_eligibility.v5","stop_mode":"conditions",
        "device_id":"1002851416","channel":1,"device_key":"ewelink:ewelink_owner_account:1002851416:1",
        "auxiliary_device_id":"BOREHOLE-1-MINI-R4-CH1","state":"Active","on_attempts":0,
        "claimed_at":NOW.isoformat(),"original_start_at":None,"provider_start_evidence":None,
        "execution_origin":"ha_reported_external_on","requested_seconds":None,"native_fail_stop_seconds":0,
        "command_adoption_evidence":output_evidence_from_snapshot(route("1002851416",now=NOW,reported="ON"),device_id="1002851416",channel=1)}
    assert ca.active_command(adopted,now=NOW+timedelta(hours=2))
    seed([{**adopted,"action":"mark_borehole_active"}])
    calls=[]
    class Transport:
        def set_state(self,**kwargs):
            calls.append(kwargs)
            assert kwargs["state"]=="OFF"
            return receipt(adopted,"OFF",at=datetime.now(timezone.utc),attempt=int(kwargs["idempotency_key"].rsplit(":",1)[1]))
        def read_output_state(self,**kwargs): return {"state":"Unknown","authoritative":False}
    active=advance_borehole_execution(eligibility=None,store=db,transport=Transport(),now=datetime.now(timezone.utc))
    assert active["status"]=="borehole_command_duty_active",active
    assert calls==[]
    done=advance_borehole_execution(eligibility=None,store=db,transport=Transport(),now=datetime.now(timezone.utc),stop_for_energy=True)
    assert done["status"]=="borehole_off_command_accepted",done
    assert len(calls)==1 and done["execution"]["commanded_runtime_seconds"]==0
    assert done["execution"].get("command_on_receipt") is None
    assert db("load_active_borehole",None) is None
    replay=db("dispatch_borehole_off_edge",{"execution_id":adopted["execution_id"],"attempt":2,"dispatch":lambda:pytest.fail("retired borehole sender")})
    assert replay["provider_command_attempted"] is False


def test_external_borehole_off_reconciles_once_under_real_store_race(db):
    from concurrent.futures import ThreadPoolExecutor
    from modules.telemetry.rootline_borehole_commissioning import (
        advance_borehole_execution, _later_reported_borehole_off)
    from tests.test_rootline_borehole_external_off import reported
    from tests.test_rootline_controller_shutdown_postgres import offline_borehole_claim
    claim=offline_borehole_claim(now=NOW)
    claim={key:value for key,value in claim.items() if key not in {"action","event_id"}}
    with ca.scope(ENV):
        assert store_module._valid_borehole_eligibility(claim)
    original={**deepcopy(claim),"state":"Active","on_attempts":1}
    original["command_on_receipt"]=receipt(original,"ON",at=NOW)
    assert ca.active_command(original,now=NOW)
    seed([{**claim,"action":"claim_borehole_before_on"},
        {**claim,"action":"claim_borehole_dispatch"},
        {**original,"action":"record_borehole_on_outcome","on_outcome":original["command_on_receipt"]},
        {**original,"action":"mark_borehole_active"}])
    assert db("load_active_borehole",None)["execution_id"]==original["execution_id"]
    observed_at=datetime.now(timezone.utc)
    external=reported(now=observed_at,changed=NOW+timedelta(hours=1))
    assert external["authoritative"] is False
    assert external["command_route"]["reported_output_state"]=="OFF"
    assert _later_reported_borehole_off(original,external,now=observed_at)
    calls=[]
    class Transport:
        def read_output_state(self,**kwargs):
            return deepcopy(external)
        def set_state(self,**kwargs):
            calls.append(kwargs)
            assert kwargs["state"]=="OFF"
            return receipt(original,"OFF",at=datetime.now(timezone.utc),
                attempt=int(kwargs["idempotency_key"].rsplit(":",1)[1]))
    def reconcile(_):
        with ca.scope(ENV):
            return advance_borehole_execution(eligibility=None,store=db,
                transport=Transport(),now=datetime.now(timezone.utc))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(reconcile,range(2)))
    assert len(results)==2 and any(row["status"]=="borehole_off_command_accepted" for row in results)
    assert len(calls)==1
    assert calls[0]["device_id"]==original["device_id"] and calls[0]["channel"]==1
    assert calls[0]["idempotency_key"]==original["execution_id"]+":OFF:1"
    assert db("load_active_borehole",None) is None
    with connect() as connection:
        rows=connection.execute("select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where event_source='rootline_irrigation_execution'").fetchall()
    terminals=[r[0] for r in rows if r[0].get("action")=="record_borehole_completed"]
    assert len(terminals)==1
    assert terminals[0]["execution_id"]==original["execution_id"]
    assert terminals[0]["consumption_key"]==claim["consumption_key"]
    assert terminals[0]["stop_reason"]=="external_off_reported"
    assert ca.duty_closed(terminals[0]) and not terminals[0]["shutdown_verified"]
    replay=db("dispatch_borehole_off_edge",{"execution_id":original["execution_id"],"attempt":2,
        "dispatch":lambda:pytest.fail("retired external-off duty must not send")})
    assert replay["provider_command_attempted"] is False
    assert len(calls)==1


def test_real_fresh_claim_and_duplicate_dispatch_are_consumed_once(db,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    for key,value in ENV.items():monkeypatch.setenv(key,value)
    result,artifact,memory,_,_=start(at=datetime.now(timezone.utc))
    claim=next(row for row in memory.rows if row["action"]=="claim_before_on")
    claim={k:v for k,v in claim.items() if k!="action"}
    assert db("record_eligibility",artifact)["success"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims=list(pool.map(lambda _:db("claim_before_on",claim),range(2)))
    assert sum(row.get("created") is True for row in claims)==1,claims
    sends=[]
    def dispatch():
        sends.append("ON")
        return receipt(claim,"ON",at=datetime.now(timezone.utc))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:db("dispatch_irrigation_on_edge",{**claim,"dispatch":dispatch}),range(2)))
    assert sends==["ON"],results
    assert sum(row.get("accepted_unambiguous") is True for row in results)==1,results
    assert db("dispatch_irrigation_on_edge",{**claim,"dispatch":lambda:pytest.fail("replayed ON")})["accepted_unambiguous"] is False


def test_real_stopping_barrier_prevents_stale_irrigation_sender(db,monkeypatch):
    for key,value in ENV.items():monkeypatch.setenv(key,value)
    _,artifact,memory,_,_=start(at=datetime.now(timezone.utc))
    claim={k:v for k,v in next(row for row in memory.rows if row["action"]=="claim_before_on").items() if k!="action"}
    assert db("record_eligibility",artifact)["success"]
    assert db("claim_before_on",claim)["created"]
    assert db("mark_stopping",{**claim,"state":"stopping","reason":"owner_stop"})["success"]
    result=db("dispatch_irrigation_on_edge",{**claim,"dispatch":lambda:pytest.fail("stale ON after stop")})
    assert result["accepted_unambiguous"] is False,result


def test_real_locked_ha_transport_sends_exact_entity_once(db,monkeypatch):
    from modules.telemetry.rootline_ifttt_transport import RootlineIFTTTTransport
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    from modules.telemetry.rootline_device_registry import get_device_contract
    from modules.telemetry import rootline_home_assistant as ha
    from tests.test_rootline_home_assistant import debug_fixture
    source={**ENV,"DATABASE_URL":URL,"ROOTLINE_HOME_ASSISTANT_URL":"https://offline.example.test",
        "ROOTLINE_HOME_ASSISTANT_TOKEN":"offline-placeholder",get_device_contract("B12345")["authority_flag"]:"true"}
    for key,value in source.items():monkeypatch.setenv(key,value)
    _,artifact,memory,_,_=start(at=datetime.now(timezone.utc))
    claim={k:v for k,v in next(row for row in memory.rows if row["action"]=="claim_before_on").items() if k!="action"}
    transport=RootlineIFTTTTransport(token_store=None,environ=source)
    claim["provider_capacity_permit"]=transport.prepare_execution_capacity(claim)
    assert db("record_eligibility",artifact)["success"]
    assert db("claim_before_on",claim)["created"]
    calls=[];devices,entities,states,debug=debug_fixture()
    class Client:
        def __init__(self,_):pass
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def request(self,kind,**fields):
            if kind=="config/device_registry/list":return devices
            if kind=="config/entity_registry/list":return entities
            if kind=="mqtt/device/debug_info":return debug
            assert kind=="rootline_observer/command"
            calls.append(fields)
            return {**fields, "version":"rootline_controller_command.v1", "accepted":True,
                "controller_command_attempted":True,"status":"controller_accepted","availability":"online",
                "consumed_at":fields["issued_at"],"responded_at":datetime.now(timezone.utc).isoformat(),"response_digest":"a"*64}
    original=ha.send_state
    monkeypatch.setattr(ha,"send_state",lambda **kwargs:original(**kwargs,client_factory=Client))
    def dispatch():
        with execution_duty(claim):
            return transport.set_state(device_id=claim["device_id"],channel=claim["channel"],state="ON",idempotency_key=claim["execution_id"]+":ON")
    # An in-memory duty cannot authorize a provider send outside the locked edge.
    assert dispatch()["provider_command_attempted"] is False
    assert calls==[]
    result=db("dispatch_irrigation_on_edge",{**claim,"dispatch":dispatch})
    assert ca.accepted(result,claim,"ON"),result
    assert len(calls)==1 and (calls[0]["device_id"],calls[0]["channel"],calls[0]["state"]) == (claim["device_id"],claim["channel"],"ON")
    assert calls[0]["attempt_id"] == claim["execution_id"]+":ON"
    assert db("dispatch_irrigation_on_edge",{**claim,"dispatch":dispatch})["accepted_unambiguous"] is False
    assert len(calls)==1


def test_managed_edge_lookup_uses_canonical_identity_and_preserves_exact_history(db):
    # The existing writer binds the indexed envelope identity to the JSON duty.
    # Keep the JSON/source predicates: sharing an envelope ID is not authority.
    import json
    identity = 'ROOTLINE-EDGE-INDEX-TEST'
    actions = ['claim_auxiliary_before_on', 'claim_auxiliary_dispatch',
        'claim_auxiliary_off_attempt', 'record_auxiliary_off_outcome']
    with connect() as c, c.cursor() as cursor:
        for number, action in enumerate(actions):
            store_module._insert_managed_event(cursor, action,
                {'execution_id':identity, 'attempt':number+1, 'state':'claimed'})
            c.commit()
        cursor.execute("select chatwoot_conversation_id,review_json->'rootline_execution'->>'execution_id' "
            "from public.sam_live_stock_conversation_review_events where chatwoot_conversation_id=%s", (identity,))
        assert cursor.fetchall() == [(identity,identity)]*len(actions)
        # Malformed/unrelated envelopes were never matching execution evidence.
        for number, (source, body) in enumerate([
            ('other_source', {'rootline_execution':{'execution_id':identity}}),
            (store_module.EVENT_SOURCE, {'rootline_execution':{'execution_id':'OTHER'}}),
            (store_module.EVENT_SOURCE, {'rootline_execution':'malformed'})]):
            cursor.execute("insert into public.sam_live_stock_conversation_review_events "
                "(review_event_id,chatwoot_conversation_id,source_agent,event_source,recommended_action,review_json) "
                "values(%s,%s,'test',%s,'test',%s::jsonb)",
                ('EDGE-UNRELATED-'+str(number),identity,source,json.dumps(body)))
        cursor.execute("select review_json->'rootline_execution' "
            "from public.sam_live_stock_conversation_review_events "
            "where event_source=%s and review_json->'rootline_execution'->>'execution_id'=%s "
            "order by created_at,review_event_id", (store_module.EVENT_SOURCE,identity))
        old_rows = [row[0] for row in cursor.fetchall()]
        class CapturedCursor:
            def execute(self, sql, parameters):
                assert 'chatwoot_conversation_id=%s' in sql
                assert parameters == (store_module.EVENT_SOURCE,identity,identity)
                cursor.execute(sql, parameters)
            def fetchall(self): return cursor.fetchall()
        actual = store_module._managed_edge_rows(CapturedCursor(),identity)
        assert actual == old_rows
        assert [row['action'] for row in actual] == actions
        cursor.execute("insert into public.sam_live_stock_conversation_review_events "
            "(review_event_id,chatwoot_conversation_id,source_agent,event_source,recommended_action,review_json) "
            "values('EDGE-WRONG-ENVELOPE','OTHER','test',%s,'test',%s::jsonb)",
            (store_module.EVENT_SOURCE,json.dumps({'rootline_execution':{'execution_id':identity}})))
        assert store_module._managed_edge_rows(cursor,identity) == actual
        assert store_module._managed_edge_retired(actual, store_module._managed_family(borehole=False))
        assert store_module._managed_edge_rows(cursor,'MISSING') == []
