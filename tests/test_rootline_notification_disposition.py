"""Offline stage2 qualification; all DB rows are synthetic and session-local."""
import importlib.util
import sys
from pathlib import Path
from copy import deepcopy
import pytest
from modules.telemetry import rootline_notification_disposition as D
from modules.telemetry import rootline_irrigation_execution_store as S
from modules.oom_sakkie import rootline_transition_notifications as N
from tests import test_rootline_notification_query_postgres as Q
@pytest.fixture
def db():
    if not Q.URL:
        pytest.skip("Explicit disposable notification database required")
    yield from Q.db.__wrapped__()
R={"owner_user_id":"10001","chat_id":"10001"}
def event(i):
    return dict(action="record_eskom_completed",execution_id="SYNTHETIC-"+str(i),
        event_id="TRANSITION-"+str(i),device_id="synthetic-eskom",desired_state="ON",
        readback=dict(authoritative=True,state="ON",device_id="synthetic-eskom",retrieved_at="2020-01-01T00:00:00+00:00"))
def put(db,i,suppress=False,**change):
    e=event(i);Q.add(db,e["event_id"],i,e)
    if suppress:
        key,body=D.expected_record(e,e["event_id"],**R);body.update(change);Q.add(db,key,1000+i,body)
    return e

def load(db):return S._load("load_notification_transitions",R,connection=db[1])

def test_prefix_333_then_new_normal(db):
    Q.epoch(db)
    for i in range(333):put(db,i,True)
    for i in range(333,343):put(db,i)
    result=load(db)
    assert result["scan_complete"] is True
    assert [x["transition"]["execution_id"] for x in result["transitions"]]==["SYNTHETIC-"+str(i) for i in range(333,341)]
    assert len([q for q,a in db[2] if "left join lateral" in q])==3

@pytest.mark.parametrize("change",[
 {"delivery_confirmed":0},{"delivery_ambiguous":0},{"delivery_definitely_not_sent":0},
 {"provider_message_id":"forged"},{"chat_id":"wrong"},{"owner_user_id":"wrong"},
 {"execution_id":"wrong"},{"transition_event_id":"wrong"},{"family_card_identity":"wrong"},
 {"notification_state":"Stopped"},{"notification_identity":"wrong"},
 {"transition_payload_sha256":"0"*64},{"disposition_manifest_sha256":"0"*64},
 {"disposition_contract":"other"},{"event_id":"wrong"},{"extra":"unexpected"}])
def test_bad_binding_does_not_suppress(db,change):
    Q.epoch(db);put(db,1,True,**change)
    assert len(load(db)["transitions"])==1

def test_suppression_terminal_later_failed_notice(db):
    Q.epoch(db);e=put(db,1,True)
    Q.notice(db,"LATER-FAIL",e["event_id"],3000,delivery_confirmed=False,delivery_ambiguous=False,delivery_definitely_not_sent=True)
    assert load(db)["transitions"]==[]

@pytest.mark.parametrize("flag",["delivery_confirmed","delivery_ambiguous","notification_projection_rejected"])
def test_invalid_disposition_cannot_replace_real_delivery_or_hold(db,flag):
    Q.epoch(db);e=put(db,1,True,disposition_contract="wrong")
    Q.notice(db,"ACTUAL",e["event_id"],50,**{flag:True})
    assert load(db)["transitions"]==[]

@pytest.mark.parametrize("flag",["delivery_confirmed","delivery_ambiguous","notification_projection_rejected"])
def test_stronger_flag_in_disposition_shaped_row_preserved(db,flag):
    Q.epoch(db);put(db,1,True,**{flag:True})
    assert load(db)["transitions"]==[]

def test_explicit_cap_not_false_empty(db,monkeypatch):
    Q.epoch(db);monkeypatch.setattr(D,"MAX_CANDIDATES",128)
    for i in range(128):put(db,i,True)
    result=load(db);assert result["scan_complete"] is False and result["status"]=="notification_scan_incomplete"

def test_recovery_rechecks_stale_batch_no_send(db):
    Q.epoch(db);e=put(db,1);stale=load(db)
    key,body=D.expected_record(e,e["event_id"],**R);Q.add(db,key,1000,body)
    calls=[]
    def store(action,payload):
        calls.append(action)
        if action=="load_notification_transitions":return stale
        assert action=="load_notification_disposition"
        return S._load(action,payload,connection=db[1])
    out=N.recover_transition_notifications(notify=lambda *a,**kw:pytest.fail("suppressed send"),store=store,**R)
    assert out["telegram_sends"]==0 and calls==["load_notification_transitions","load_notification_disposition"]

def test_new_notice_normal_and_retry_identity(db):
    Q.epoch(db);e=put(db,1);Q.notice(db,"FAILED",e["event_id"],50,delivery_definitely_not_sent=True,event_id="FAILED")
    calls=[];writes=[]
    def store(action,payload):
        if action.startswith("load_"):return S._load(action,payload,connection=db[1])
        writes.append(payload);return {"success":True}
    def notify(state,payload,**kw):
        calls.append((state,kw));return dict(provider_delivery_confirmed=True,provider_message_id="synthetic",telegram_sends=1)
    out=N.recover_transition_notifications(notify=notify,store=store,**R)
    assert out["notification_count"]==1 and calls==[("Started",{"retry_proof_identity":"FAILED"})]
    assert writes[0]["delivery_confirmed"] is True

def test_missing_recipient_no_effects():
    result=N.recover_transition_notifications(notify=lambda *a,**k:pytest.fail(),store=lambda *a:pytest.fail())
    assert result["status"]=="notification_recipient_unproven"


from tests.test_rootline_active_supervision import reports

@pytest.mark.parametrize("scheduler_owner", [None,"","42","99"])
def test_real_default_gateway_passes_authenticated_recipient(monkeypatch,reports,scheduler_owner):
    from modules.oom_sakkie import automatic_reassessment_store as schedules_module
    from modules.oom_sakkie import rootline_transition_notifications as live_notices
    from modules.telemetry import rootline_water_energy_plan as plans
    from tests.test_rootline_active_supervision import ScheduleStore,ENV,HEADERS,payload,NOW
    from datetime import timedelta
    from modules.oom_sakkie import telegram_gateway as G
    schedules=ScheduleStore();schedules.rows["prior:outcome"]={"specialist":"ROOTLINE","status":"completed","next_due_at":(NOW+timedelta(minutes=30)).isoformat()}
    monkeypatch.setattr(schedules_module,"automatic_reassessment_store",schedules)
    monkeypatch.setattr(plans,"ensure_due_daily_program",lambda **kw:({"success":True,"status":"reused"},200))
    calls=[];control=[]
    original_recover=N.recover_transition_notifications
    def recover(**kwargs):
        calls.append((kwargs["owner_user_id"],kwargs["chat_id"]))
        return original_recover(**kwargs,store=lambda action,body:{"epoch":{"since":"2020-01-01"},"transitions":[],"scan_complete":True})
    monkeypatch.setattr(live_notices,"recover_transition_notifications",recover)
    source={**ENV,"ROOTLINE_AUTONOMOUS_BC_ENABLED":"false"}
    source.pop("ROOTLINE_REASSESSMENT_OWNER_USER_ID",None)
    if scheduler_owner is not None:source["ROOTLINE_REASSESSMENT_OWNER_USER_ID"]=scheduler_owner
    monkeypatch.setattr("modules.telemetry.rootline_controller_availability.notify_controller_availability",lambda **kw:{"success":True,"telegram_sends":0})
    value,status=G.handle_rootline_reassessment_trigger(payload(due_at=NOW.isoformat(),trigger_timestamp=NOW.isoformat(),evidence_cutoff=(NOW-timedelta(seconds=1)).isoformat()),
        HEADERS,source,scheduler_now=NOW,supervision_clock=lambda:NOW,
        schedule_store=None,state_store=lambda *a:{"success":True,"created":True},
        managed_device_cycle=lambda **kw:(control.append("control") or {"success":True,"status":"no_eligible_managed_device_task","hardware_commands":0}),
        active_supervision_cycle=lambda **kw:{"success":True,"status":"no_active_irrigation","active_execution_found":False},
        provider_notification_cycle=lambda **kw:{"success":True,"telegram_sends":0},
        input_notification_cycle=lambda **kw:{"success":True,"telegram_sends":0})
    if scheduler_owner=="99":
        assert status==200 and not calls and control
        assert list(schedules.rows.values())[-1]["equipment_notification_status"]=="notification_recipient_unproven"
        return
    assert status==200,value
    assert calls==[("42","42")]
    assert list(schedules.rows.values())[-1]["equipment_notification_status"]=="rootline_transition_notifications_observed"
