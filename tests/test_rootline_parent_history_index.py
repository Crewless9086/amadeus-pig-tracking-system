"""Full parent-history parity and unforced PostgreSQL custom/generic access."""
from copy import deepcopy
from datetime import timedelta
import json
import os
from pathlib import Path
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb
from modules.telemetry import rootline_irrigation_history as history
from scripts import rootline_accounting_index as index
from tests.test_rootline_auxiliary_inventory_index import db, connect, NOW

ORIGINAL = "select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where event_source='rootline_irrigation_execution' and review_json->'rootline_execution'->>'action'=any(%s)"

def current_query(cutoff=None):
    calls=[]
    class Read:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def cursor(self):return self
        def execute(self,q,args=None):calls.append((q,args))
        def fetchall(self):return []
        def fetchone(self):return (NOW,)
    assert history.read_canonical_irrigation_history(connect=Read,now=NOW,evidence_cutoff=cutoff)['status']=='Available'
    return calls[-1]

def seed(db):
    with connect() as c:
        c.execute(db.query("""insert into public.sam_live_stock_conversation_review_events
            select 'history-'||n,'rootline_irrigation_execution',%s::timestamptz+n*interval '1 microsecond',
                jsonb_build_object('rootline_execution',jsonb_build_object('action',
                case when n<=4768 then (%s::text[])[1+(n%%10)] else 'record_notification_delivery' end,
                'execution_id','execution-'||n,'zone_id','A12345','padding',repeat(md5(n::text),64)))
            from generate_series(1,37405) n"""),(NOW,list(history.PARENT_ACCOUNTING_ACTIONS)))
        # Full JSON extraction semantics, excluded malformed rows and tied ordering.
        edge_rows=[None,[],"bad",{}, {"action":None},{"action":3},{"action":["mark_active"]},
            {"action":"mark_active","execution_id":"tie-z","zone_id":"A12345","opaque":{"proof":[1,None,"x"]}},
            {"action":"mark_active","execution_id":"tie-a","zone_id":"A12345","opaque":{"proof":[2,None,"y"]}}]
        for n,payload in enumerate(edge_rows):
            c.execute(db.query("insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)"),
                ('edge-'+str(n),'rootline_irrigation_execution',NOW,Jsonb({'rootline_execution':payload})))
        c.execute(db.query("insert into public.sam_live_stock_conversation_review_events values(%s,%s,%s,%s)"),
            ('other-source','other_source',NOW,Jsonb({'rootline_execution':{'action':'mark_active'}})))
        c.execute(db.query('analyze public.sam_live_stock_conversation_review_events'))


def test_parameterized_original_generic_plan_cannot_use_partial_index(db):
    seed(db)
    with connect() as c:
        c.execute(db.query(index.PARENT_HISTORY_CREATE_SQL.replace(' CONCURRENTLY','')))
        c.execute('set local plan_cache_mode=force_generic_plan')
        c.execute(db.query('prepare old_history(text[]) as '+ORIGINAL.replace('%s','$1')+' order by created_at,review_event_id'))
        plan=c.execute(sql.SQL('explain (format json) execute old_history({})').format(sql.Literal(list(history.PARENT_ACCOUNTING_ACTIONS)))).fetchone()[0]
        assert index.PARENT_HISTORY_INDEX_NAME not in json.dumps(plan)

@pytest.mark.parametrize('cutoff',[None,NOW+timedelta(microseconds=4000)])
def test_full_rows_order_and_projection_equal_with_unforced_index_plans(db,cutoff):
    seed(db);query,args=current_query(cutoff)
    before=ORIGINAL+(' and created_at<=%s' if cutoff is not None else '')+' order by created_at,review_event_id'
    measurements=[]
    with connect() as c:
        expected=c.execute(db.query(before),args).fetchall()
        measurements.append({'before':c.execute('explain(analyze,buffers,format json) '+db.query(before),args).fetchone()[0]})
        c.execute(db.query(index.PARENT_HISTORY_CREATE_SQL.replace(' CONCURRENTLY','')))
        definition=c.execute('select pg_get_indexdef(to_regclass(%s))',(db.query('public.'+index.PARENT_HISTORY_INDEX_NAME),)).fetchone()[0]
        assert definition==db.query(index.PARENT_HISTORY_EXPECTED_DEFINITION)
        c.execute(db.query('analyze public.sam_live_stock_conversation_review_events'))
        for mode in ('auto','force_custom_plan','force_generic_plan'):
            c.execute('set local plan_cache_mode='+mode)
            prepared=query.replace('%s','$1',1).replace('%s','$2',1)
            types='text[],timestamptz' if cutoff is not None else 'text[]'
            c.execute(db.query('prepare parent_'+mode+'('+types+') as '+prepared))
            command=sql.SQL('execute parent_'+mode+'({})').format(sql.SQL(',').join(sql.Literal(v) for v in args))
            actual=c.execute(command).fetchall()
            assert actual==expected
            plan=c.execute(sql.SQL('explain(analyze,buffers,format json) ')+command).fetchone()[0]
            assert index.PARENT_HISTORY_INDEX_NAME in json.dumps(plan),json.dumps(plan)
            measurements.append({mode:plan})
        baseline=history.project_canonical_irrigation_history([],snapshot_cutoff=NOW)
        candidate=deepcopy(baseline)
        history._attach_parent_jobs(baseline,[r[0] for r in expected],canonical_ordered=True)
        history._attach_parent_jobs(candidate,[r[0] for r in actual],canonical_ordered=True)
        assert candidate==baseline
    destination=os.getenv('ROOTLINE_INDEX69_REPORT')
    if destination:Path(destination+('-cutoff' if cutoff else '-all')+'.json').write_text(json.dumps(measurements,indent=2))


def test_exact_action_predicates_and_original_parameters_stay_aligned():
    import re
    query,args=current_query()
    literal=query.split('any(ARRAY[',1)[1].split(']::text[])',1)[0]
    assert tuple(re.findall("'([^']+)'",literal))==history.PARENT_ACCOUNTING_ACTIONS
    assert tuple(re.findall("'([^']+)'",index.PARENT_HISTORY_CREATE_SQL.split('ARRAY[',1)[1].split(']',1)[0]))==history.PARENT_ACCOUNTING_ACTIONS
    assert args==(list(history.PARENT_ACCOUNTING_ACTIONS),)
    cutoff=NOW+timedelta(seconds=1)
    assert current_query(cutoff)[1]==(list(history.PARENT_ACCOUNTING_ACTIONS),cutoff)
