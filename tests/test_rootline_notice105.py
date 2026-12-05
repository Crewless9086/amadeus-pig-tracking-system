"""Network-denied real gateway notice separation and immutable delivery checks."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta
import pytest
from test_oom_sakkie_rootline_reassessment_delivery import memory_store, current, payload, ENV, HEADERS
from modules.oom_sakkie.telegram_gateway import handle_rootline_reassessment_trigger

NOW=datetime(2026,12,5,10,tzinfo=timezone.utc)


def value():
    return {**current('Recommend','2026-12-05'), 'evidence_cutoff':NOW.isoformat(), 'generated_at':NOW.isoformat(),
        'next_reassessment':{'trigger':'canonical_plan_reassessment','at':NOW.isoformat()},
        'recommendations':[{'subject':'C12345','status':'Recommend','reason':'Water is due.',
             'zone_decision':'Run later','live_adjustment_reason':'saved_serial_slot_not_yet_due',
             'weekly_obligation':{'status':'available','ledger_complete_through':NOW.isoformat(),
                'delivery_debt_days':1,'remaining_weekly_obligation_days':1,'completed_days':3,
                'expected_days_by_now':4,'week_start':'2026-11-30'},
             'planned_duration_minutes':60,'planned_start_at':'2026-12-05T15:00:00+02:00','planned_end_at':'2026-12-05T16:00:00+02:00'}]}


def proof(result, **changes):
    return {'contract_version':'rootline_control_check.v1','source':'scheduled_rootline_supervision',
        'success':True,'status':'no_active_irrigation','observed_at':NOW.isoformat(),
        'result_id':result['result_id'],**changes}


def gateway(store, deliveries, result, language='en', delivery=None):
    def send(parsed, answer, **kwargs):
        deliveries.append((deepcopy(answer),deepcopy(kwargs)))
        return delivery or {'success':True,'status':'family_message_delivered',
            'telegram_message_id':str(100+len(deliveries)),'telegram_sends':1}
    return handle_rootline_reassessment_trigger({**payload(),'language':language},HEADERS,ENV,
        specialist_loader=lambda:deepcopy(result),state_store=store,
        scheduler_now=NOW,family_delivery=send)


@pytest.mark.parametrize('language',['en','af'])
def test_one_daily_plan_then_concise_incident_recovery_and_recurrence(language):
    rows,store=memory_store(); sent=[]; base=value()
    base['control_check']=proof(base)
    first,http=gateway(store,sent,base,language)
    assert http==200 and first['notification_kind']=='plan'
    warning={**base,'generation':'G2','control_observation':'unverified'}
    incident,http=gateway(store,sent,warning,language)
    assert http==200 and incident['notification_kind']=='control_incident'
    again,http=gateway(store,sent,{**warning,'generation':'G3','control_observation':'deadline_deferred'},language)
    assert http==200 and again['telegram_sends']==0
    recovery,http=gateway(store,sent,base,language)
    assert http==200 and recovery['notification_kind']=='control_recovery'
    repeated,http=gateway(store,sent,base,language)
    assert repeated['telegram_sends']==0
    second_incident,http=gateway(store,sent,warning,language)
    assert second_incident['notification_kind']=='control_incident'
    assert second_incident['notification_identity']!=incident['notification_identity']
    assert len(sent)==4
    delivered=[row for row in rows.values() if row.get('delivery_state')=='delivered']
    assert [row['notification_kind'] for row in delivered]==['plan','control_incident','control_recovery','control_incident']
    assert len({row['owner_schedule_fingerprint'] for row in delivered})==1
    for row in delivered[1:]:
        assert len(row['answer'])<500 and '15:00' not in row['answer']
    assert all(row['hardware_commands']==0 for row in (first,incident,recovery,second_incident))


@pytest.mark.parametrize('bad',['absent','failed','stale','future','naive','wrong_result','wrong_source','empty_status','empty_result'])
def test_warning_absence_never_proves_recovery(bad):
    rows,store=memory_store(); sent=[]; base=value()
    gateway(store,sent,{**base,'control_observation':'unverified'})
    candidate=deepcopy(base)
    changes={'failed':{'success':False},'stale':{'observed_at':(NOW-timedelta(seconds=301)).isoformat()},
        'future':{'observed_at':(NOW+timedelta(seconds=1)).isoformat()},
        'naive':{'observed_at':NOW.replace(tzinfo=None).isoformat()},
        'wrong_result':{'result_id':'OTHER'},'wrong_source':{'source':'other'},'empty_status':{'status':''}}
    if bad=='empty_result':candidate['result_id']=''
    if bad!='absent':candidate['control_check']=proof(candidate,**changes.get(bad,{}))
    result,http=gateway(store,sent,candidate)
    assert http==200 and result['telegram_sends']==0 and len(sent)==1
    candidate['result_id']=base['result_id']
    candidate['control_check']=proof(candidate)
    recovered,http=gateway(store,sent,candidate)
    assert http==200 and recovered['notification_kind']=='control_recovery' and len(sent)==2


@pytest.mark.parametrize('change',['duration','slot','question','date'])
def test_real_plan_change_is_full_plan_even_during_warning(change):
    _,store=memory_store();sent=[];base=value()
    gateway(store,sent,base)
    changed=deepcopy(base);changed['control_observation']='unverified'
    if change=='duration':changed['recommendations'][0]['planned_duration_minutes']=90
    elif change=='slot':
        changed['recommendations'][0]['planned_start_at']='2026-12-05T16:00:00+02:00'
        changed['recommendations'][0]['planned_end_at']='2026-12-05T17:00:00+02:00'
    elif change=='question':changed['owner_brief']['family_fact_needed']='Is the tank empty?'
    else:changed['operating_date']='2026-12-06'
    result,http=gateway(store,sent,changed)
    assert http==200 and result['notification_kind']=='plan' and len(sent)==2


def test_older_ambiguous_unchanged_plan_not_bypassed_by_newer_delivered():
    rows,store=memory_store();sent=[];base=value()
    first,_=gateway(store,sent,base)
    old=deepcopy(rows[first['notification_identity']]);old.update(identity='OLDER',delivery_state='ambiguous')
    rows['OLDER']=old;before=deepcopy(old)
    # load_delivered still finds the newer confirmed packet.
    result,http=gateway(store,sent,base)
    assert http==202 and result['status']=='rootline_reassessment_delivery_ambiguous'
    assert len(sent)==1 and rows['OLDER']==before


def test_known_unsent_retries_immutable_original_packet():
    rows,store=memory_store();sent=[];base=value()
    first,_=gateway(store,sent,base,delivery={'success':False,'status':'family_message_delivery_failed','telegram_sends':0})
    identity=first['notification_identity'];before=deepcopy(rows[identity])
    result,http=gateway(store,sent,{**base,'generation':'G2','result_id':'R2'})
    assert http==200 and result['notification_identity']==identity
    assert sent[0][0]['answer']==sent[1][0]['answer']==before['answer']
    assert rows[identity]['result_id']==before['result_id']


def test_incomplete_inventory_contains_without_delivery():
    _,original=memory_store();sent=[]
    def store(action,identity,payload):
        if action=='load_unresolved':return {'complete':False,'packets':[]}
        return original(action,identity,payload)
    result,http=gateway(store,sent,value())
    assert http==202 and not sent and result['status']=='rootline_reassessment_delivery_inventory_unavailable'


def test_actual_scheduled_gateway_records_positive_supervision_and_concise_recovery(monkeypatch):
    from test_oom_sakkie_automatic_reassessment_scheduler import memory_store as schedule_memory, scheduled_payload
    monkeypatch.setattr('modules.telemetry.rootline_execution_runtime.supervise_rootline_active_execution',
        lambda **kwargs: {'success':True,'status':'no_active_irrigation','active_execution_found':False,
            'hardware_commands':0,'telegram_sends':0,'writes_farm_data':False})
    rows,state=memory_store();_,schedules=schedule_memory();sent=[];cycles=[]
    for index,healthy in enumerate((True,False,False,True,True,False,True)):
        clock=NOW+timedelta(minutes=index*15)
        current=value();current.update(evidence_cutoff=clock.isoformat(),result_id='R'+str(index),generation='G'+str(index))
        current['next_reassessment']['at']=(clock+timedelta(minutes=15)).isoformat()
        incoming={**scheduled_payload(due_at=clock.isoformat(),evidence_cutoff=clock.isoformat()),
            **payload(),'trigger_id':'AUTO-'+str(index),'trigger_timestamp':clock.isoformat()}
        def cycle(**kwargs):
            cycles.append(healthy)
            return {'success':healthy,'status':'zone_contained' if healthy else 'execution_deadline_deferred',
                'hardware_commands':0,'telegram_messages':0,'writes_farm_data':False}
        def deliver(parsed,result,**kwargs):
            sent.append(deepcopy(result))
            return {'success':True,'status':'family_message_delivered','telegram_message_id':str(900+len(sent)),'telegram_sends':1}
        result,http=handle_rootline_reassessment_trigger(incoming,HEADERS,
            {**ENV,'ROOTLINE_AUTONOMOUS_BC_ENABLED':'true'},specialist_loader=lambda:current,
            state_store=state,schedule_store=schedules,scheduler_now=clock,
            family_delivery=deliver,execution_cycle=cycle)
        assert http==(200 if healthy else 202), str(result)
        assert result['hardware_commands']==0
    delivered=[row for row in rows.values() if row.get('delivery_state')=='delivered']
    assert len(cycles)==7 and len(sent)==5
    assert [row['notification_kind'] for row in delivered]==['plan','control_incident','control_recovery','control_incident','control_recovery']
    for row in delivered:
        check=row['control_check_evidence']
        assert check['source']=='scheduled_rootline_supervision' and check['result_id']==row['result_id']
        if row['notification_kind']=='control_recovery':
            assert check['success'] is True and check['observed_at']


def test_confirmed_delivery_survives_later_outer_deadline_without_resend():
    from test_oom_sakkie_automatic_reassessment_scheduler import memory_store as schedule_memory, scheduled_payload
    from modules.oom_sakkie.automatic_reassessment_scheduler import run_due_reassessment
    rows,state=memory_store();_,schedule=schedule_memory();sent=[];base=value()
    base['control_check']=proof(base)
    def invoke():
        delivered,http=gateway(state,sent,base)
        assert http==200 and delivered['delivery_record']['success'] is True
        return {**delivered,'success':False,'status':'scheduled_reassessment_evidence_deadline_exceeded',
            'execution_status':'planner_hold_or_no_dispatchable_zone',
            'plan_delivery_status':'delivered_current_irrigation_plan',
            'plan_delivery_underlying_status':'family_message_delivered',
            'report_effects_unknown':False,'provider_effects_unknown':False}
    outer=run_due_reassessment(payload=scheduled_payload(due_at=NOW.isoformat(),evidence_cutoff=NOW.isoformat()),
        invoke=invoke,store=schedule,now=NOW)
    assert outer['terminal_outcome']=='contained' and outer['telegram_sends']==1
    assert outer['plan_delivery_status']=='delivered_current_irrigation_plan'
    next_result,http=gateway(state,sent,{**base,'generation':'G2'})
    assert http==200 and next_result['telegram_sends']==0 and len(sent)==1
    assert len([v for v in rows.values() if v.get('delivery_state')=='delivered'])==1


@pytest.mark.parametrize('reverse',[False,True])
@pytest.mark.parametrize('obstacle,expected',[
    ('ambiguous','rootline_reassessment_delivery_ambiguous'),
    ('legacy_unknown','rootline_reassessment_legacy_delivery_unresolved'),
    ('dateless_unknown','rootline_reassessment_legacy_delivery_unresolved'),
    ('multiple_pending','rootline_reassessment_pending_packet_requires_reconciliation'),
    ('multiple_pending_ambiguous','rootline_reassessment_delivery_ambiguous'),
])
def test_complete_inventory_precedes_any_pending_retry(reverse,obstacle,expected):
    rows,original=memory_store(); sent=[];base=value()
    first,_=gateway(original,sent,base,delivery={'success':False,'status':'family_message_delivery_failed','telegram_sends':0})
    old=deepcopy(rows[first['notification_identity']]);old['identity']='OLDER'
    old['delivery_state']='pending' if obstacle=='multiple_pending' else 'ambiguous'
    if obstacle in {'legacy_unknown','dateless_unknown'}:
        for key in ('answer','owner_schedule_answer','owner_schedule_version','owner_schedule_fingerprint'):
            old.pop(key,None)
        if obstacle=='dateless_unknown':old.pop('operating_date',None)
    if obstacle=='multiple_pending_ambiguous':
        pending=deepcopy(old);pending.update(identity='SECOND_PENDING',delivery_state='pending')
        rows[pending['identity']]=pending
    rows[old['identity']]=old;before=deepcopy(rows)
    def store(action,identity,body):
        result=original(action,identity,body)
        if action=='load_unresolved' and reverse:result['packets'].reverse()
        return result
    result,http=gateway(store,sent,base)
    assert http==202 and result['status']==expected and result['telegram_sends']==0
    assert len(sent)==1
    assert all(rows[key]==row for key,row in before.items())


@pytest.mark.parametrize('reverse',[False,True])
@pytest.mark.parametrize('isolation',['owner','date'])
def test_unrelated_ambiguity_does_not_retry_or_mutate_foreign_packet(reverse,isolation):
    rows,original=memory_store();sent=[];base=value()
    first,_=gateway(original,sent,base,delivery={'success':False,'status':'family_message_delivery_failed','telegram_sends':0})
    foreign=deepcopy(rows[first['notification_identity']]);foreign.update(identity='FOREIGN',delivery_state='ambiguous')
    if isolation=='owner':foreign.update(owner_user_id='99',chat_id='99')
    else:foreign['operating_date']='2026-12-04'
    rows['FOREIGN']=foreign;before=deepcopy(foreign)
    def store(action,identity,body):
        result=original(action,identity,body)
        if action=='load_unresolved' and reverse:result['packets'].reverse()
        return result
    result,http=gateway(store,sent,base)
    assert http==200 and result['notification_identity']==first['notification_identity']
    assert len(sent)==2 and rows['FOREIGN']==before
