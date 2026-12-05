"""Full-history mixer query parity on the existing explicitly leased test database."""
from datetime import datetime, timezone
import hashlib
import importlib
import json
import random
import time

import pytest
from psycopg.types.json import Jsonb
from tests.test_rootline_command_mode_postgres import URL, connect, schema

store = importlib.import_module("modules.telemetry.rootline_irrigation_execution_store")
pytestmark = pytest.mark.skipif(not URL, reason="explicit leased local PostgreSQL required")

ORIGINAL_SQL = "with source_events as materialized (\n            select review_json->'rootline_execution' as body, created_at, review_event_id\n            from public.sam_live_stock_conversation_review_events\n            where event_source=%s\n        ), classified as (\n            select body, created_at, review_event_id,\n                body->>'execution_id' as execution_id,\n                bool_or(body->>'auxiliary_device_id'='FERTILIZER-MIXER-CH2'\n                    or body->>'device_type'='fertilizer_mixer'\n                    or (body->>'device_id'='100204d497' and body->>'channel'='2'))\n                    over (partition by body->>'execution_id') as mixer_execution\n            from source_events\n        )\n        select body from classified\n        where execution_id is not null and mixer_execution\n        order by created_at,review_event_id"


@pytest.fixture
def empty_history():
    with connect() as connection:
        connection.execute("truncate public.sam_live_stock_conversation_review_events")
    yield


def insert(connection, identity, body, *, source=None, created_at="2026-12-05T12:00:00Z"):
    connection.execute("""insert into public.sam_live_stock_conversation_review_events
        (review_event_id,created_at,chatwoot_conversation_id,source_agent,event_source,
         recommended_action,review_json) values (%s,%s,'synthetic-mixer-query',
         'rootline_backend',%s,'synthetic-query-parity',%s)""",
        (identity,created_at,source or store.EVENT_SOURCE,Jsonb({"rootline_execution":body})))


def original(cursor):
    cursor.execute(ORIGINAL_SQL,(store.EVENT_SOURCE,))
    return [row[0] for row in cursor.fetchall()]


@pytest.mark.parametrize("plan_mode",["auto","force_custom_plan","force_generic_plan"])
def test_full_sequence_parity_preserves_sparse_ancient_future_and_conflicting_rows(empty_history,plan_mode):
    expected=[]
    with connect() as c:
        c.execute("select set_config('plan_cache_mode',%s,true)",(plan_mode,))
        for identity,binding in (("aux",{"auxiliary_device_id":"FERTILIZER-MIXER-CH2"}),
                                 ("type",{"device_type":"fertilizer_mixer"}),
                                 ("wire",{"device_id":"100204d497","channel":2}),
                                 ("string-wire",{"device_id":"100204d497","channel":"2"})):
            rows=[{"execution_id":identity,"action":"sparse-before","unknown":None},
                  {"execution_id":identity,"action":"unrecognized-marker",**binding},
                  {"execution_id":identity,"action":"sparse-off","attempt":7},
                  {"execution_id":identity,"action":"conflicting-binding","device_type":"fertilizer_injection_valve"}]
            for i,body in enumerate(rows):
                insert(c,identity+str(i),body,created_at="1900-01-01T00:00:00Z" if i==0 else "2100-01-01T00:00:00Z" if i==3 else "2026-12-05T12:00:00Z")
            expected.extend(rows)
            insert(c,"other-source-"+identity,{"execution_id":identity,"action":"wrong-source"},source="other-source")
        for i,body in enumerate((None,False,0,[],"text",{},
                {"execution_id":None,"device_type":"fertilizer_mixer"},
                {"execution_id":"unrelated","device_type":"fertilizer_injection_valve"},
                {"execution_id":"wrong-channel","device_id":"100204d497","channel":1})):
            insert(c,"excluded-"+str(i),body)
        with c.cursor() as cursor:
            before=original(cursor)
            actual=store._mixer_reservation_rows(cursor)
        assert actual==before
        assert len(actual)==len(expected)
        assert all(row in actual for row in expected)
        assert [r['action'] for r in actual[:4]]==['sparse-before']*4
        assert [r['action'] for r in actual[-4:]]==['conflicting-binding']*4


@pytest.mark.parametrize("execution_id",["",0,False,True,[],{},["x",2],{"x":1},"é/未知"])
def test_json_text_identity_semantics_are_unchanged(empty_history,execution_id):
    with connect() as c:
        marker={"execution_id":execution_id,"device_type":"fertilizer_mixer"}
        sparse={"execution_id":execution_id,"action":"unknown-without-binding"}
        insert(c,"a",marker);insert(c,"b",sparse)
        with c.cursor() as cursor:
            assert store._mixer_reservation_rows(cursor)==original(cursor)==[marker,sparse]


def test_randomized_malformed_binding_values_match_original_exactly(empty_history):
    rng=random.Random(109)
    values=[None,False,True,0,1,2,2.0,"2",{},[],["2"],{"id":"2"},
            "FERTILIZER-MIXER-CH2","fertilizer_mixer","100204d497","wrong"]
    with connect() as c:
        for i in range(1200):
            body={"execution_id":"exec-"+str(i%60),"action":"synthetic"}
            for field in ("auxiliary_device_id","device_type","device_id","channel"):
                if rng.randrange(3):body[field]=rng.choice(values)
            insert(c,f"fuzz-{i:05d}",body)
        with c.cursor() as cursor:
            before=original(cursor)
            assert before
            assert store._mixer_reservation_rows(cursor)==before


def test_reader_uses_caller_snapshot_and_observes_next_committed_history(empty_history):
    with connect() as writer:
        insert(writer,"a",{"execution_id":"snapshot","device_type":"fertilizer_mixer"})
    with connect() as reader:
        reader.execute("set transaction isolation level repeatable read")
        with reader.cursor() as cursor:
            first=store._mixer_reservation_rows(cursor)
            with connect() as writer:
                insert(writer,"b",{"execution_id":"snapshot","action":"late-sparse-off"})
            assert store._mixer_reservation_rows(cursor)==first
            assert original(cursor)==first
    with connect() as reader,reader.cursor() as cursor:
        assert len(store._mixer_reservation_rows(cursor))==2
        assert store._mixer_reservation_rows(cursor)==original(cursor)


def test_toasted_history_completeness_with_existing_indexes_and_three_second_bound(empty_history):
    # Full evidence bodies made the old all-body materialization spill even
    # though only a small subset belonged to mixer executions. No cutoff is safe.
    payload="".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(256))
    with connect() as c:
        c.execute("create index if not exists idx_sam_review_source_created on public.sam_live_stock_conversation_review_events(event_source,created_at desc,review_event_id)")
        with c.cursor().copy("""copy public.sam_live_stock_conversation_review_events
            (review_event_id,created_at,chatwoot_conversation_id,source_agent,
             event_source,recommended_action,review_json) from stdin""") as cp:
            for i in range(40000):
                body={"execution_id":"large-"+str(i//5),"action":"synthetic-"+str(i%5),"nested_evidence":payload}
                if i%5==0:body['auxiliary_device_id']='FERTILIZER-MIXER-CH2' if i%1000==0 else 'OTHER'
                cp.write_row((f"large-{i:08d}","2026-12-01T00:00:00Z","synthetic","rootline_backend",store.EVENT_SOURCE,"synthetic",Jsonb({"rootline_execution":body})))
        c.execute("analyze public.sam_live_stock_conversation_review_events")
    with connect() as c,c.cursor() as cursor:
        for mode in ("auto","force_custom_plan","force_generic_plan"):
            cursor.execute("select set_config('statement_timeout','3000',true),set_config('plan_cache_mode',%s,true)",(mode,))
            selected=store._mixer_reservation_rows(cursor)
            assert len(selected)==200
            assert {r['execution_id'] for r in selected}=={'large-'+str(i) for i in range(0,8000,200)}
            assert all(r['nested_evidence']==payload for r in selected)
