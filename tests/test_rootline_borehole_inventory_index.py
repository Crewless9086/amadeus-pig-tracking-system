"""Exact borehole predicate parity and existing partial-index access."""
import json
from datetime import timedelta
from modules.telemetry import rootline_irrigation_execution_store as es
from scripts import rootline_accounting_index as index
from tests.test_rootline_auxiliary_inventory_index import db, connect, NOW
_BOREHOLE_CANDIDATE_SQL = "with ledger as materialized (\n    select b.body->>'action' as action,\n        b.body->>'execution_id' as identity,\n        b.body->>'state' as state,\n        (jsonb_typeof(b.body) is not distinct from 'object'\n         and jsonb_typeof(b.body->'action') is not distinct from 'string'\n         and jsonb_typeof(b.body->'execution_id') is not distinct from 'string') as supported,\n        created_at, review_event_id\n    from public.sam_live_stock_conversation_review_events\n    cross join lateral (select review_json->'rootline_execution' as body offset 0) b\n    where event_source=%s\n      and (jsonb_typeof(b.body) is distinct from 'object'\n        or jsonb_typeof(b.body->'action') is distinct from 'string'\n        or b.body->>'action'=any(%s))\n), envelope_guard as (\n    select coalesce(bool_and(supported),false) as supported from ledger\n), candidate as (\n    select identity from ledger\n    where action='claim_borehole_before_on'\n       or (action='mark_borehole_active' and state='Active')\n    order by created_at desc,review_event_id limit 1\n)\nselect g.supported, e.review_json->'rootline_execution'\nfrom envelope_guard g left join candidate c on g.supported\nleft join ledger l on g.supported and l.identity=c.identity\nleft join public.sam_live_stock_conversation_review_events e\n    on e.review_event_id=l.review_event_id\norder by l.created_at desc,l.review_event_id"
_BOREHOLE_IDLE_SQL = "with ledger as materialized (\n    select case when jsonb_typeof(b.body)='object' then\n        (select coalesce(jsonb_object_agg(key,value),'{}'::jsonb)\n         from jsonb_each(b.body) where key=any(case when b.body->>'action'='record_borehole_completed'\n            then array['action','execution_id','acceptance_mode','device_id','channel',\n                'claimed_at','command_duty_closed','command_off_receipt','shutdown_verified','operational_proof',\n                'canonical_completion_evidence','provider_final_off_evidence',\n                'physical_completion_evidence','provider_start_evidence']\n            else array['action','execution_id','state'] end))\n        else b.body end as compact_body,\n        b.body->>'execution_id' as identity,\n        (jsonb_typeof(b.body) is not distinct from 'object'\n         and jsonb_typeof(b.body->'action') is not distinct from 'string'\n         and jsonb_typeof(b.body->'execution_id') is not distinct from 'string') as row_supported,\n        (b.body->>'action' in ('record_borehole_aborted','record_execution_not_dispatched')\n         or b.body->'terminal_contract' is not null and b.body->'terminal_contract'<>'null'::jsonb) as whole_record,\n        created_at, review_event_id\n    from public.sam_live_stock_conversation_review_events\n    cross join lateral (select review_json->'rootline_execution' as body offset 0) b\n    where event_source=%s\n      and (jsonb_typeof(b.body) is distinct from 'object'\n        or jsonb_typeof(b.body->'action') is distinct from 'string'\n        or b.body->>'action'=any(%s))\n), guarded as (\n    select *, bool_and(row_supported) over () as supported,\n        bool_or(whole_record) over (partition by identity) as whole_group\n    from ledger\n)\nselect supported, case when supported is not true or whole_group is true then\n    (select e.review_json->'rootline_execution'\n     from public.sam_live_stock_conversation_review_events e\n     where e.review_event_id=g.review_event_id)\n    else compact_body end\nfrom guarded g order by created_at desc,review_event_id"

def test_indexed_candidate_and_idle_equal_original_rows_and_use_index(db):
    values=[("noise"+str(i),NOW+timedelta(microseconds=i),{"rootline_execution":{"action":"record_notification_delivery","execution_id":"N"+str(i),"padding":"x"*2000}}) for i in range(1500)]
    values += [("claim",NOW,{"rootline_execution":{"action":"claim_borehole_before_on","execution_id":"B","state":"claimed"}}),
        ("active",NOW+timedelta(seconds=1),{"rootline_execution":{"action":"mark_borehole_active","execution_id":"B","state":"Active"}})]
    db.add(values)
    plans=[]
    with connect() as c:
        args=(es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))
        baseline=c.execute("explain (analyze,buffers,format json) "+db.query(_BOREHOLE_CANDIDATE_SQL),args).fetchone()[0]
        plans.append({"baseline":baseline})
        c.execute(db.query(index.BOREHOLE_CREATE_SQL.replace(" CONCURRENTLY", "")))
        c.execute(db.query("analyze public.sam_live_stock_conversation_review_events"))
        actual=c.execute("select pg_get_indexdef(to_regclass(%s))",(db.query("public."+index.BOREHOLE_INDEX_NAME),)).fetchone()[0]
        assert actual==db.query(index.BOREHOLE_EXPECTED_DEFINITION), (actual, db.query(index.BOREHOLE_EXPECTED_DEFINITION))
        for before,after in ((_BOREHOLE_CANDIDATE_SQL,es._BOREHOLE_CANDIDATE_SQL),(_BOREHOLE_IDLE_SQL,es._BOREHOLE_IDLE_SQL)):
            args=(es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))
            assert c.execute(db.query(before),args).fetchall()==c.execute(db.query(after),args).fetchall()
            plan=c.execute("explain (analyze,buffers,format json) "+db.query(after),args).fetchone()[0]
            plans.append({"indexed":plan})
            assert index.BOREHOLE_INDEX_NAME in json.dumps(plan), json.dumps(plan)
    db.add([("malformed",NOW+timedelta(seconds=2),{"rootline_execution":"invalid"})])
    with connect() as c:
        args=(es.EVENT_SOURCE,sorted(es._BOREHOLE_STATE_ACTIONS))
        assert c.execute(db.query(_BOREHOLE_CANDIDATE_SQL),args).fetchall()==c.execute(db.query(es._BOREHOLE_CANDIDATE_SQL),args).fetchall()
        assert c.execute(db.query(_BOREHOLE_IDLE_SQL),args).fetchall()==c.execute(db.query(es._BOREHOLE_IDLE_SQL),args).fetchall()

    import os
    from pathlib import Path
    destination=os.environ.get("ROOTLINE_INDEX69_REPORT")
    if destination: Path(destination).write_text(json.dumps(plans,indent=2),encoding="utf-8")
