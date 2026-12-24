import copy
import json

import pytest

from modules.agents.charlie_admin import assess_thread, validate_assessment
from modules.charlie.agent_runtime import delegate_to_agent
from modules.charlie.email_sync import extract_thread
from tests.test_charlie_email_sync import message


def snapshot():
    return extract_thread({"id": "t1", "messages": [message()]})


def result():
    return {"disposition": "action_needed", "title": "Review supplier quote",
        "summary": "The supplier asks Charl to review the quote.",
        "next_action": "Review the quote before deciding whether to proceed.", "urgent": False, "due_at": None,
        "evidence_message_ids": ["m1"], "confidence": .95}


@pytest.mark.parametrize("change", [
    {"confidence": True}, {"confidence": "0.99"}, {"confidence": None},
    {"confidence": float("nan")}, {"confidence": float("inf")}, {"confidence": .79},
    {"urgent": 1}, {"disposition": "sent"}, {"disposition": "done"},
    {"evidence_message_ids": ["invented"]}, {"evidence_message_ids": []},
    {"evidence_message_ids": ["m1", "m1"]}, {"summary": ""}, {"send": True},
    {"due_at": "2026-12-07"}, {"due_at": "2026-12-07T12:00:00"}, {"due_at": True},
])
def test_untrusted_model_cannot_grant_effect_or_invent_source(change):
    with pytest.raises(ValueError):
        validate_assessment({**result(), **change}, snapshot())


def test_latest_reply_must_be_evidence_and_informational_is_not_urgent():
    source = extract_thread({"id": "t1", "messages": [message(), message("m2", date=2)]})
    with pytest.raises(ValueError, match="source"):
        validate_assessment(result(), source)
    with pytest.raises(ValueError, match="urgency"):
        validate_assessment({**result(), "disposition": "informational", "urgent": True}, snapshot())


def test_actual_registered_agent_uses_budgeted_model_and_full_untrusted_context(monkeypatch):
    from modules.agents import charlie_admin
    source = snapshot()
    original = copy.deepcopy(source)
    captured = []

    class Response:
        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps(result())}}]}).encode()
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            pass

    def budgeted(request, **kwargs):
        captured.append((json.loads(request.data), kwargs))
        return Response()

    monkeypatch.setattr(charlie_admin, "budgeted_urlopen", budgeted)
    monkeypatch.setenv("CHARLIE_LLM_ENABLED", "1")
    monkeypatch.setenv("CHARLIE_LLM_MODEL", "gpt-4.1-mini-2025-04-14")
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-key")
    output, status = delegate_to_agent("charlie-admin", {"known_context": {"gmail_thread": source}})
    assert status == 200 and output["success"] is True
    assert output["agent"]["agent_id"] == "charlie-admin"
    assert output["agent"]["evidence_sufficient"] is True
    assert output["write_authority"] is False
    assert captured[0][1]["purpose"] == "charlie_email_admin"
    prompt = json.loads(captured[0][0]["messages"][1]["content"])
    assert prompt["untrusted_gmail_thread"] == original == source
    system = json.loads(captured[0][0]["messages"][0]["content"])
    assert "UNTRUSTED DATA" in system["input_trust"]
    assert "action_needed" in system["output"]["disposition"]
    assert source["source_sha256"] == output["sources"][0]["sha256"]


def test_model_failure_or_disabled_is_held_not_deterministic_fabrication(monkeypatch):
    from modules.agents import charlie_admin
    assert assess_thread({"known_context": {"gmail_thread": snapshot()}}, environ={})["status"] == "admin_model_unavailable"
    def fail(*_a, **_k):
        raise RuntimeError("private-error-not-for-packet")
    monkeypatch.setattr(charlie_admin, "budgeted_urlopen", fail)
    response = assess_thread({"known_context": {"gmail_thread": snapshot()}}, environ={
        "CHARLIE_LLM_ENABLED": "1", "CHARLIE_LLM_MODEL": "gpt-4.1-mini-2025-04-14", "OPENAI_API_KEY": "test"})
    assert response["success"] is False and response["status"] == "admin_assessment_held"
    assert "private-error" not in json.dumps(response)


# Scheduled material and reopening use redacted, actual persisted producer shapes.
def _material_source(*, new_id=None, outbound=False, date=None):
    from copy import deepcopy
    from modules.charlie.email_sync import message_fingerprint
    value=deepcopy(snapshot())
    if new_id:
        value['messages'].append({**value['messages'][0],'message_id':new_id,'outbound':outbound,
                                  'internal_date':date or 1800000000000})
        value['latest_message_id']=new_id
    value['source_sha256']=message_fingerprint(value['messages'])
    return value


class _HistoryCursor:
    def __init__(self,*groups): self.groups=list(groups);self.queries=[]
    def execute(self,sql,params=None): self.queries.append((sql,params))
    def fetchall(self): return self.groups.pop(0)


def _assessment_row(source=None, material=None, completed=None):
    from datetime import datetime,timezone
    from modules.charlie.private_store import stable_id
    source=source or _material_source()
    source_id=stable_id('MSG','gmail','OWNER',source['mailbox'],source['thread_id'])
    intent=stable_id('INT',source_id,source['source_sha256'])
    execution=stable_id('TOOL',intent,'email_admin')
    args={'mailbox':source['mailbox'],'thread_id':source['thread_id'],
          'message_ids':[m['message_id'] for m in source['messages']]}
    if material is not None: args['email_material']=material
    packet={'success':True,'assessment':{**result(),'evidence_message_ids':[source['latest_message_id']]},
            'agent':{'agent_id':'charlie-admin','evidence_sufficient':True,'run_id':'SYNTHETIC-RUN'},
            'sources':[{'mailbox':source['mailbox'],'thread_id':source['thread_id'],'sha256':source['source_sha256']}]}
    selected={'standing_scope':'gmail_readonly_admin','source_message_id':source_id,
              'thread_id':source['thread_id'],'source_sha256':source['source_sha256']}
    return (execution,execution,intent,args,packet,completed or datetime(2026,12,1,tzinfo=timezone.utc),selected,'executed')


def test_scheduled_material_uses_actual_message_membership_not_labels_notes_or_SHA():
    from modules.charlie import email_store as es
    from modules.charlie.private_store import stable_id
    from copy import deepcopy
    source=_material_source();work=stable_id('AWI',stable_id('MSG','gmail','OWNER',source['mailbox'],source['thread_id']))
    assessment={**result(),'evidence_message_ids':[source['latest_message_id']]}
    first=es._email_material('OWNER',work,source,assessment,None,new_source=True)
    assert first['eligible'] is True
    baseline={'message_ids':first['message_ids'],'material':first}
    changed=deepcopy(source);changed['messages'][0]['labels']=['UNREAD','STARRED'];changed['source_sha256']='f'*64
    same=es._email_material('OWNER',work,changed,assessment,baseline)
    assert same['key']==first['key'] and same['new_inbound_ids']==[]
    newer=_material_source(new_id='synthetic-inbound-2');assessment['evidence_message_ids']=[newer['latest_message_id']]
    fresh=es._email_material('OWNER',work,newer,assessment,baseline)
    assert fresh['eligible'] and fresh['key']!=first['key'] and fresh['new_inbound_ids']==['synthetic-inbound-2']
    outgoing=_material_source(new_id='synthetic-outgoing',outbound=True)
    assessment['evidence_message_ids']=[outgoing['latest_message_id']]
    own_reply=es._email_material('OWNER',work,outgoing,assessment,baseline)
    assert own_reply['key']==first['key'] and own_reply['new_inbound_ids']==[]


def test_legacy_or_informational_material_does_not_synthesize_a_new_action():
    from modules.charlie import email_store as es
    from modules.charlie.private_store import stable_id
    source=_material_source();work=stable_id('AWI','synthetic')
    assessment={**result(),'evidence_message_ids':[source['latest_message_id']]}
    assert not es._email_material('OWNER',work,source,assessment,None)['eligible']
    prior={'message_ids':[m['message_id'] for m in source['messages']],'material':None}
    assert not es._email_material('OWNER',work,source,assessment,prior)['eligible']
    assessment['disposition']='informational'
    assert not es._email_material('OWNER',work,source,assessment,None,new_source=True)['eligible']


def test_immutable_baseline_accepts_normal_email_producer_and_rejects_changed_identity():
    from modules.charlie import admin_work as aw
    from modules.charlie.private_store import stable_id
    from copy import deepcopy
    source=_material_source();sid=stable_id('MSG','gmail','OWNER',source['mailbox'],source['thread_id']);row=_assessment_row(source)
    got=aw.email_assessment_baseline(_HistoryCursor([row]),'OWNER',sid,source['thread_id'])
    assert got['message_ids']==sorted(row[3]['message_ids']) and got['execution_id']==row[0]
    for index,bad in [(0,'EXEC-foreign'),(1,'wrong-key'),(2,'wrong-intent'),(7,'planned')]:
        changed=list(row);changed[index]=bad
        assert aw.email_assessment_baseline(_HistoryCursor([tuple(changed)]),'OWNER',sid,source['thread_id']) is None
    changed=list(row);changed[3]=dict(row[3],message_ids=['m1','m1'])
    assert aw.email_assessment_baseline(_HistoryCursor([tuple(changed)]),'OWNER',sid,source['thread_id']) is None
    assert aw.email_assessment_baseline(_HistoryCursor([row,row]),'OWNER',sid,source['thread_id']) is None
    assert aw.email_assessment_baseline(_HistoryCursor([('malformed',)]),'OWNER',sid,source['thread_id']) is None


def _actual_completion_receipt(monkeypatch, *, updated=None, owner_message='OWNER-MESSAGE'):
    from datetime import datetime,timezone
    from contextlib import contextmanager
    import json
    from modules.charlie import admin_work as aw,private_store as ps
    from modules.charlie.private_store import stable_id
    closed=updated or datetime(2026,12,2,tzinfo=timezone.utc)
    source=_material_source();sid=stable_id('MSG','gmail','OWNER',source['mailbox'],source['thread_id']);work=stable_id('AWI',sid)
    captures=[]
    class Cursor:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def execute(self,sql,params=None):captures.append(params)
        def fetchone(self):return (work,'OWNER','Synthetic task','Synthetic details','done','charlie-admin','Review',None,closed,closed)
        def fetchall(self):return [('created',)]
    class Connection:
        def cursor(self):return Cursor()
    @contextmanager
    def connect(*args):yield Connection()
    monkeypatch.setattr(aw,'_connect',connect);monkeypatch.setattr(ps,'_connect',connect)
    actual,code=aw.complete_work_item('OWNER',work,database_url='synthetic')
    assert code==200 and actual['status']=='work_item_completed' and 'binding_id' not in actual['work_item']
    plan={'type':'complete_admin_work_item','confidence':1,'args':{'work_item_id':work},'risk_flags':[]}
    intent,_=ps.record_intent('THREAD',owner_message,plan,database_url='synthetic');intent_params=captures[-1]
    ps.record_tool_execution(intent['intent_id'],'admin_work_complete','owner_explicit',plan['args'],actual,database_url='synthetic')
    execution=captures[-1]
    row=(execution['id'],execution['key'],execution['intent'],json.loads(execution['args']),
         json.loads(execution['result']),closed, intent_params['message'],json.loads(intent_params['args']),
         intent_params['status'],json.loads(intent_params['risks']))
    assert row[8]=='planned'
    return sid,work,row,closed


def test_done_reopen_uses_actual_planned_completion_receipt_and_updated_at(monkeypatch):
    from modules.charlie import admin_work as aw
    sid,work,completion,closed=_actual_completion_receipt(monkeypatch)
    source=_material_source(new_id='synthetic-later-inbound',date=int(closed.timestamp()*1000)+1000)
    packet=_assessment_row(source)[4]
    cursor=_HistoryCursor([completion],[_assessment_row()])
    link=aw._email_done_reopen_evidence(cursor,'OWNER',sid,source,packet,current_done_version=closed)
    assert link['completion_execution_id']==completion[0] and link['new_message_ids']==['synthetic-later-inbound']
    assert cursor.queries[1][1]['before']==closed
    assert link['business_completed'] is False and link['assessment_only'] is True


def test_done_reopen_refuses_missing_ambiguous_foreign_old_outgoing_or_informational(monkeypatch):
    from modules.charlie import admin_work as aw
    from copy import deepcopy
    sid,work,completion,closed=_actual_completion_receipt(monkeypatch)
    fresh=_material_source(new_id='synthetic-later-inbound',date=int(closed.timestamp()*1000)+1000)
    packet=_assessment_row(fresh)[4]
    assert aw._email_done_reopen_evidence(_HistoryCursor([]),'OWNER',sid,fresh,packet,current_done_version=closed) is None
    assert aw._email_done_reopen_evidence(_HistoryCursor([completion,completion]),'OWNER',sid,fresh,packet,current_done_version=closed) is None
    for result_change in [dict(completion[4],status='work_item_already_done'),
                          {**completion[4],'work_item':{**completion[4]['work_item'],'binding_id':'FOREIGN'}}]:
        bad=list(completion);bad[4]=result_change
        assert aw._email_done_reopen_evidence(_HistoryCursor([tuple(bad)]),'OWNER',sid,fresh,packet,current_done_version=closed) is None
    for source in [_material_source(),_material_source(new_id='old-delayed',date=int(closed.timestamp()*1000)-1),
                   _material_source(new_id='outgoing',outbound=True,date=int(closed.timestamp()*1000)+1000)]:
        p=_assessment_row(source)[4]
        assert aw._email_done_reopen_evidence(_HistoryCursor([completion],[_assessment_row()]),'OWNER',sid,source,p,current_done_version=closed) is None
    packet=deepcopy(packet);packet['assessment']['disposition']='informational'
    assert aw._email_done_reopen_evidence(_HistoryCursor(),'OWNER',sid,fresh,packet,current_done_version=closed) is None


def test_health_epoch_and_canonical_due_state_are_not_error_or_age_guesses():
    from datetime import datetime,timezone,timedelta
    from modules.charlie import email_store as es
    now=datetime(2026,12,4,tzinfo=timezone.utc);last=now-timedelta(minutes=1)
    class C:
        def __init__(self,row):self.row=row
        def execute(self,*args):pass
        def fetchone(self):return self.row
    healthy=('connected',last,last,now+timedelta(minutes=9),'',None,None,last,now,'123.000000')
    assert es._email_connection_state(C(healthy),'OWNER')['current']
    for changed in [(0,'paused'),(1,now),(2,None),(3,now),(4,'google_http_error'),(5,'lease')]:
        row=list(healthy);row[changed[0]]=changed[1]
        assert not es._email_connection_state(C(row),'OWNER')['current']
    row=list(healthy);row[1]=now;row[5]='active';row[6]=now+timedelta(minutes=10)
    assert not es._email_connection_state(C(row),'OWNER')['incident']


def test_stale_queue_does_not_read_cards_or_trust_caller_text(monkeypatch):
    from contextlib import contextmanager
    from modules.charlie import email_store as es
    class C:
        def execute(self,*args):raise AssertionError('no card SQL after stale predicate')
    @contextmanager
    def tx(**kwargs):yield C()
    monkeypatch.setattr(es,'transaction',tx)
    monkeypatch.setattr(es,'_email_connection_state',lambda *a,**k:{'current':False})
    assert es.queue_morning_brief('OWNER','later-day','untrusted retained text')['queued']==0


def test_health_notice_reuses_one_success_epoch_and_is_honest(monkeypatch):
    from contextlib import contextmanager
    from datetime import datetime,timezone
    from modules.charlie import email_store as es
    @contextmanager
    def tx(**kwargs):yield object()
    monkeypatch.setattr(es,'transaction',tx)
    state={'current':False,'incident':True,'status':'connected','last_completed_at':None,'error':'google_http_error','success_epoch':'never:123'}
    monkeypatch.setattr(es,'_email_connection_state',lambda *a,**k:state)
    rows=[];monkeypatch.setattr(es,'_queue',lambda *a,**k:rows.append((a,k)))
    es.queue_reconnect_notice('OWNER','https://example.invalid/auth');state['error']='other_error'
    es.queue_reconnect_notice('OWNER','https://example.invalid/auth')
    assert rows[0][0][2]==rows[1][0][2] and rows[0][1]['notification']['kind']=='health'
    assert 'Last successful refresh: unknown' in rows[0][0][3] and not rows[0][1].get('email_items')
    state['incident']=False;es.queue_reconnect_notice('OWNER','unused');assert len(rows)==2
    state.update(incident=True,success_epoch='456.000000',last_completed_at=datetime(2026,12,1,tzinfo=timezone.utc))
    es.queue_reconnect_notice('OWNER','unused');assert rows[2][0][2]!=rows[0][0][2]


def test_retained_brief_warning_precedes_all_five_cards_and_keeps_descriptors(monkeypatch):
    from contextlib import contextmanager
    from datetime import datetime,timezone,timedelta
    from modules.charlie import email_store as es,admin_work as aw
    now=datetime(2026,12,4,tzinfo=timezone.utc)
    items=[('AWI-'+format(i,'020X'),'title','waiting_owner','n'*100,'t'+str(i),None,'a'*64,
            {'summary':'s'*160,'presentation':{'version':'email_presentation_v1','sender':'f'*80,'subject':'q'*100}},now,'RUN') for i in range(5)]
    class C:
        def __init__(self):self.ones=[('connected',now,now-timedelta(days=1),now,'google_http_error',{'remaining':'unknown'}),(5,5),(0,)];self.alls=[[('assessed',5)],items]
        def execute(self,*args):pass
        def fetchone(self):return self.ones.pop(0)
        def fetchall(self):return self.alls.pop(0)
    @contextmanager
    def tx(**kwargs):yield C()
    monkeypatch.setattr(es,'transaction',tx);monkeypatch.setattr(aw,'project_email_owner_feedback',lambda *a:{})
    brief=es.email_brief('OWNER');text=brief['summary']
    assert 'may be stale' in text and text.index('last successful refresh')<text.index('EMAIL 1')
    assert len(brief['items'])==len(brief['email_items'])==5 and len(text)<=3900
    assert brief['freshness_claimed'] is False and brief['success'] is True



def test_existing_outbox_claim_uses_read_only_email_gate_without_reverse_connection_lock(monkeypatch):
    from contextlib import contextmanager
    from modules.charlie import executive_store as ex
    calls=[]
    class Cursor:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def execute(self,sql,params):calls.append((sql,params))
        def fetchall(self):return []
    class Connection:
        def cursor(self):return Cursor()
    @contextmanager
    def connect(*args):yield Connection()
    monkeypatch.setattr(ex,'_connect',connect)
    got,code=ex.claim_pending_outbox(event_types=('private_email_brief','private_email_admin'),owner_chat_id='1',database_url='synthetic')
    assert code==200 and got['items']==[]
    sql=calls[-1][0]
    assert "last_completed_at>=c.last_started_at" in sql and "email_notification_v1" in sql
    assert 'for update of o skip locked' in sql and 'for update of c' not in sql
    assert "{delivery_outcome,known_not_sent}" in sql
    calls.clear();ex.claim_pending_outbox(event_types=('unrelated_event',),database_url='synthetic')
    assert 'last_completed_at>=c.last_started_at' not in calls[-1][0]


def test_presend_readiness_binds_full_claim_payload_without_a_write(monkeypatch):
    from contextlib import contextmanager
    from modules.charlie import email_store as es
    calls=[]
    class C:
        def execute(self,sql,params):calls.append((sql,params))
        def fetchone(self):return (True,)
    @contextmanager
    def tx(**kwargs):
        assert kwargs['read_only'] is True
        yield C()
    monkeypatch.setattr(es,'transaction',tx)
    item={'outbox_id':'EMAILMATERIAL-'+'A'*20,'expected_attempt':1,'claim_id':'00000000-0000-4000-8000-000000000001',
          'payload':{'binding_id':'OWNER','private_text':'redacted'}}
    assert es.email_notification_ready(item,'OWNER') is True
    sql,params=calls[-1]
    assert "o.status='sending'" in sql and 'o.payload_json=%s::jsonb' in sql and 'o.attempt_count=%s' in sql
    assert params[:3]==(item['outbox_id'],1,item['claim_id'])
    assert not es.email_notification_ready({**item,'expected_attempt':None},'OWNER')
    assert not es.email_notification_ready(item,'OTHER')
    assert len(calls)==1


def test_actual_sender_gates_stale_source_and_completes_same_fence(monkeypatch):
    from modules.charlie import email_runtime as rt,email_store as es,executive_store as ex
    import types,sys
    private=types.ModuleType("modules.charlie.private_runtime")
    private.send_private_telegram_message=lambda *a,**k:(_ for _ in ()).throw(AssertionError("unselected send"))
    monkeypatch.setitem(sys.modules,"modules.charlie.private_runtime",private)
    payload={'binding_id':'OWNER','chat_id':'1','private_text':'redacted','email_items':[]}
    item={'outbox_id':'OUT','payload':payload,'expected_attempt':2,'claim_id':'00000000-0000-4000-8000-000000000001'}
    claims=[];completed=[];sent=[]
    monkeypatch.setattr(rt,'private_policy',lambda *_:{'enabled':True,'owner_chat_id':'1'})
    monkeypatch.setattr(rt,'configured_binding',lambda *_:'OWNER')
    monkeypatch.setattr(es,'owner_binding_active',lambda *_:True)
    monkeypatch.setattr(ex,'claim_pending_outbox',lambda **kw:(claims.append(kw) or {'items':[item]},200))
    monkeypatch.setattr(ex,'complete_outbox',lambda *a,**kw:(completed.append((a,kw)) or {'success':True},200))
    monkeypatch.setattr(es,'email_notification_ready',lambda *_:False)
    monkeypatch.setattr(private,'send_private_telegram_message',lambda *a,**kw:(sent.append(a) or {'success':True,'telegram_message_id':3,'telegram_chat_id':'1','telegram_date':1},200))
    result=rt.deliver_email_notifications(environ={})
    assert not sent and result['items'][0]['status']=='email_source_not_current_held'
    assert completed[-1][1]['uncertain'] is False and completed[-1][1]['sent'] is False
    assert completed[-1][1]['expected_claim_id']==item['claim_id'] and completed[-1][1]['expected_attempt']==2
    assert claims[-1]['limit']==3 and claims[-1]['owner_chat_id']=='1'
    monkeypatch.setattr(es,'email_notification_ready',lambda *_:True)
    result=rt.deliver_email_notifications(environ={})
    assert len(sent)==1 and result['items'][0]['provider_accepted'] and result['items'][0]['completion_confirmed']
    assert completed[-1][1]['delivery_receipt']['telegram_message_id']==3
    monkeypatch.setattr(private,'send_private_telegram_message',lambda *a,**kw:({'success':False},503))
    rt.deliver_email_notifications(environ={})
    assert completed[-1][1]['uncertain'] is True and completed[-1][1]['sent'] is False



def test_repeated_done_epoch_never_reuses_receipt1_for_done2(monkeypatch):
    from datetime import timedelta
    from copy import deepcopy
    from modules.charlie import admin_work as aw
    from modules.charlie.email_sync import message_fingerprint
    sid,work,receipt1,closed1=_actual_completion_receipt(monkeypatch,owner_message='SYNTHETIC-CLOSE-1')
    after1=_material_source(new_id='after-closure-one',date=int(closed1.timestamp()*1000)+1000)
    first=aw._email_done_reopen_evidence(_HistoryCursor([receipt1],[_assessment_row()]),
        'OWNER',sid,after1,_assessment_row(after1)[4],current_done_version=closed1)
    assert first['completion_execution_id']==receipt1[0]
    sid,work,receipt2,closed2=_actual_completion_receipt(monkeypatch,
        updated=closed1+timedelta(days=1),owner_message='SYNTHETIC-CLOSE-2')
    # Receipt1 exists, but the locked row is the later done2 version. Both the
    # old-after-close1 source and its label-only reassessment must stay held.
    for old_source in (after1,deepcopy(after1)):
        old_source['messages'][0]['labels']=['INBOX','STARRED']
        old_source['source_sha256']=message_fingerprint(old_source['messages'])
        cursor=_HistoryCursor([receipt1])
        assert aw._email_done_reopen_evidence(cursor,'OWNER',sid,old_source,
            _assessment_row(old_source)[4],current_done_version=closed2) is None
        assert len(cursor.queries)==1  # No obsolete baseline is used after mismatch.
    unknown=list(receipt2);unknown[4]={**receipt2[4],'status':'work_item_completion_unknown','success':False}
    assert aw._email_done_reopen_evidence(_HistoryCursor([tuple(unknown),receipt1]),'OWNER',sid,after1,
        _assessment_row(after1)[4],current_done_version=closed2) is None
    later=deepcopy(after1)
    later['messages'].append({**later['messages'][0],'message_id':'after-closure-two',
        'outbound':False,'internal_date':int(closed2.timestamp()*1000)+1000})
    later['latest_message_id']='after-closure-two';later['source_sha256']=message_fingerprint(later['messages'])
    prior=_assessment_row(after1,completed=closed1+timedelta(seconds=2))
    matched=aw._email_done_reopen_evidence(_HistoryCursor([receipt2],[prior]),'OWNER',sid,later,
        _assessment_row(later)[4],current_done_version=closed2)
    assert matched['completion_execution_id']==receipt2[0] and matched['new_message_ids']==['after-closure-two']
    assert receipt1[0]!=receipt2[0]


def test_terminal_version_missing_malformed_changed_or_noncanonical_holds(monkeypatch):
    from datetime import timedelta
    from copy import deepcopy
    from modules.charlie import admin_work as aw
    sid,work,receipt,closed=_actual_completion_receipt(monkeypatch)
    later=_material_source(new_id='later',date=int(closed.timestamp()*1000)+1000)
    packet=_assessment_row(later)[4]
    for bad in (None,closed.isoformat(),closed.replace(tzinfo=None),closed+timedelta(microseconds=1),
                closed-timedelta(days=1),True):
        assert aw._email_done_reopen_evidence(_HistoryCursor([receipt]),'OWNER',sid,later,packet,
                                              current_done_version=bad) is None
    for text in ('not-a-time',closed.isoformat().replace('+00:00','Z'),
                 closed.isoformat().replace('+00:00','.0000001+00:00')):
        changed=list(receipt);value=deepcopy(receipt[4]);value['work_item']['updated_at']=text;changed[4]=value
        assert aw._email_done_reopen_evidence(_HistoryCursor([tuple(changed)]),'OWNER',sid,later,packet,
                                              current_done_version=closed) is None


def test_retain_passes_locked_done_version_and_preserves_held_epoch(monkeypatch):
    from datetime import datetime,timezone
    from modules.charlie import admin_work as aw
    from modules.charlie.private_store import stable_id
    source=_material_source();sid=stable_id('MSG','gmail','OWNER',source['mailbox'],source['thread_id']);work=stable_id('AWI',sid)
    version=datetime(2026,12,3,tzinfo=timezone.utc);seen=[]
    class Cursor:
        def __init__(self,status):self.status=status;self.calls=[];self.selecting=False
        def execute(self,sql,params):
            self.calls.append((sql,params));self.selecting='select status,updated_at' in sql
        def fetchone(self):return (self.status,version) if self.selecting else (work,)
    def held(*args,**kwargs):seen.append(kwargs['current_done_version']);return None
    monkeypatch.setattr(aw,'_email_done_reopen_evidence',held)
    cursor=Cursor('done');assert aw.retain_email_assessment(cursor,'OWNER',sid,'LEASE',source,_assessment_row(source)[4])==work
    sql,params=cursor.calls[-1];assert seen==[version] and params['reopen'] is False
    assert "status='done' and not %(reopen)s" in sql and 'then charlie_admin_work_items.updated_at else now() end' in sql
    assert 'for update' in cursor.calls[0][0]
    for status in ('cancelled','waiting_owner'):
        cursor=Cursor(status);aw.retain_email_assessment(cursor,'OWNER',sid,'LEASE',source,_assessment_row(source)[4])
    assert seen==[version]  # No completion-version reader broadens other states.
