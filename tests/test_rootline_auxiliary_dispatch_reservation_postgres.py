"""Reservation is durable consumption, not hardware authority; final gates remain live."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime,timezone,timedelta
import pytest
from tests.test_rootline_backend_no_send_postgres import failed
from tests.test_rootline_mixer_reservations_postgres import db,schema,URL,connect,seed,store,Wire,advance_auxiliary_execution
from tests.test_rootline_mixer_reservations import event
from tests.test_rootline_command_mode import start
from tests.test_rootline_injector_owner_authority_postgres import canonical
from tests.test_rootline_owner_controls_postgres import database_url,sql
pytestmark=pytest.mark.skipif(not URL,reason="explicit assigned disposable database required")


def claim_rows():
    _,_,memory,_,_=start(at=datetime.now(timezone.utc)-timedelta(minutes=12))
    parent=memory.active
    claim={k:v for k,v in failed()[0].items() if k not in ("action","event_id")}
    now=datetime.now(timezone.utc)
    claim.update(claimed_at=now.isoformat(),primary_stop_deadline=(now+timedelta(seconds=600)).isoformat(),
        zone_execution_id=parent["execution_id"],**{k:parent[k] for k in ("zone_id","job_id","job_sha256","segment_identity")})
    return claim,parent,[event(r["action"],{k:v for k,v in r.items() if k not in ("action","event_id")}) for r in memory.rows]+[event("claim_auxiliary_before_on",claim)]


def test_reservation_skips_duplicate_reads_but_final_edge_checks_once(db,monkeypatch):
    from modules.telemetry import rootline_owner_controls as owner
    claim,parent,rows=claim_rows();seed(rows);trace=[]
    pump=store._shared_fertilizer_pump_busy;check=owner.owner_start_allowed;insert=store._insert_managed_event
    def pumping(*a,**k):trace.append("pump");return pump(*a,**k)
    def owning(*a,**k):trace.append("owner");return check(*a,**k)
    def recording(cursor,action,body):trace.append(action);return insert(cursor,action,body)
    monkeypatch.setattr(store,"_shared_fertilizer_pump_busy",pumping)
    monkeypatch.setattr(owner,"owner_start_allowed",owning)
    monkeypatch.setattr(store,"_insert_managed_event",recording)
    result=store._dispatch_auxiliary_on_edge({**claim,"dispatch":lambda:trace.append("sender") or {"accepted_unambiguous":True}})
    assert result["accepted_unambiguous"]
    assert trace==["claim_auxiliary_dispatch","pump","owner","sender"]
    assert not store._dispatch_auxiliary_on_edge({**claim,"dispatch":lambda:pytest.fail("consumed ON must not replay")})["accepted_unambiguous"]


@pytest.mark.parametrize("change",["pause","pump","parent"])
def test_intertransaction_changes_refuse_on_then_retire_without_off(db,monkeypatch,change):
    from modules.oom_sakkie import bounded_postgres_read as bounded
    from tests.test_rootline_owner_controls_postgres import settings_request,preview_apply
    claim,parent,rows=claim_rows();seed(rows);original=bounded.connect_bounded_rootline_postgres;calls=[];other=[]
    def changed():
        if change=="pause":
            preview_apply(URL,settings_request(URL,device="injection",mode="paused",fields={"max_pulses_per_run":4},key="preview-race-pause"),key="apply-race-pause")
        elif change=="parent":seed([event("mark_stopping",{**parent,"state":"Stopping"})])
        else:
            other.append(event("contain_auxiliary_device",{"execution_id":"OTHER-MIXER-HOLD","auxiliary_device_id":"FERTILIZER-MIXER-CH2",
                "device_id":"100204d497","channel":2,"manual_isolation_active":True,"state":"Contained"}))
            seed(other)
    @contextmanager
    def connected(**kwargs):
        calls.append(True);first=len(calls)==1
        with original(**kwargs) as connection:yield connection
        if first:changed()
    with monkeypatch.context() as scoped:
        scoped.setattr(bounded,"connect_bounded_rootline_postgres",connected)
        result=store._dispatch_auxiliary_on_edge({**claim,"dispatch":lambda:pytest.fail("changed final gate must not send ON")})
    assert result["provider_command_attempted"] is False
    assert result["no_send_contract"]=="rootline_locked_auxiliary_rejection.v1"
    assert result["status"]=={"pause":"owner_automatic_start_paused","pump":"shared_fertilizer_pump_busy","parent":"parent_edge_authority_revoked"}[change]
    seed([event("record_auxiliary_on_outcome",{**claim,"on_outcome":result})])
    wire=Wire(monkeypatch,reported=True)
    recovered=advance_auxiliary_execution(eligibility=None,store=db,transport=wire.transport,auxiliary_device_id="FERTILIZER-INJECTION-CH1")
    assert recovered["status"]=="execution_not_dispatched",recovered
    assert wire.services==[]
    assert not recovered["execution"]["shutdown_verified"]
    assert not store._dispatch_auxiliary_on_edge({**claim,"dispatch":lambda:pytest.fail("retired consumed attempt cannot replay")})["accepted_unambiguous"]
    if other:
        with connect() as c,c.cursor() as cur:
            assert store._auxiliary_containment_state(cur,"FERTILIZER-MIXER-CH2")["contained"]
            assert store._managed_edge_rows(cur,"OTHER-MIXER-HOLD")==other


@pytest.mark.parametrize("fault",["no_dispatch","extra_response","attempted","old_untyped","active"])
def test_local_gate_rejection_does_not_promote_unknown_history(db,fault):
    claim,parent,rows=claim_rows()
    result={"accepted_unambiguous":False,"provider_command_attempted":False,"status":"parent_edge_authority_revoked",
        "provider":"rootline_backend","no_send_contract":"rootline_locked_auxiliary_rejection.v1"}
    if fault=="extra_response":result["controller_response"]={"accepted":True}
    if fault=="attempted":result["provider_command_attempted"]=True
    if fault=="old_untyped":result.pop("no_send_contract")
    if fault!="no_dispatch":rows.append(event("claim_auxiliary_dispatch",claim))
    rows.append(event("record_auxiliary_on_outcome",{**claim,"on_outcome":result}))
    if fault=="active":rows.append(event("mark_auxiliary_active",{**claim,"state":"Active"}))
    seed(rows)
    assert not store._retire_controller_not_sent(claim).get("success")


@pytest.mark.parametrize("change",["pause","pump","parent","ha_unsent","normal"])
def test_full_start_coordinator_retires_proven_unsent_before_any_off(db,canonical,monkeypatch,change):
    from modules.oom_sakkie import bounded_postgres_read as bounded
    from modules.telemetry.rootline_water_energy_plan import _active_irrigation_context
    from modules.telemetry.rootline_auxiliary_management import build_auxiliary_eligibility
    from modules.telemetry.rootline_timed_control import timed_control_scope
    from modules.telemetry import rootline_command_acceptance as ca
    from tests.test_rootline_command_mode import Transport,ENV
    from tests.test_rootline_owner_controls_postgres import settings_request,preview_apply
    claim,parent,rows=claim_rows();seed(rows[:-1]);now=datetime.now(timezone.utc)
    context=_active_irrigation_context(parent,[],True,"SYNTHETIC-BATCH",now=now)
    context.update(premix_command_accepted=False,fertilizer_history_complete_through=now.isoformat(),injection_policy=canonical[3]["injection_policy"])
    context["zone_output_evidence"]=Transport(__import__("types").SimpleNamespace(active=parent),lambda:now).read_output_state(device_id=parent["device_id"],channel=parent["channel"])
    safety=Transport(None,lambda:now).read_safety_configuration(device_id="100204d497",channel=1)
    with ca.scope(ENV),timed_control_scope(ENV):
        artifact=build_auxiliary_eligibility(task={"auxiliary_device_id":"FERTILIZER-INJECTION-CH1"},
            safety=safety,context=context,flags={"ROOTLINE_FERTILIZER_INJECTION_ENABLED":True},now=now)
    assert artifact["eligible"],artifact
    assert artifact["maximum_duration_seconds"]==600 and artifact["injection_policy"]["pulses_per_60_minutes"]==2
    db("record_auxiliary_eligibility",artifact)
    wire=Wire(monkeypatch,reported=True);wire.transport.environ["ROOTLINE_FERTILIZER_INJECTION_ENABLED"]="true"
    monkeypatch.setenv("ROOTLINE_FERTILIZER_INJECTION_ENABLED","true")
    original=bounded.connect_bounded_rootline_postgres
    insert=store._insert_managed_event;armed=[False];changed=[False]
    def change_after_commit():
        if change=="pause":preview_apply(URL,settings_request(URL,device="injection",mode="paused",fields=canonical[2],key="preview-full-pause"),key="apply-full-pause")
        elif change=="parent":seed([event("mark_stopping",{**parent,"state":"Stopping"})])
        elif change=="pump":seed([event("contain_auxiliary_device",{"execution_id":"OTHER-MIXER-FULL-HOLD",
            "auxiliary_device_id":"FERTILIZER-MIXER-CH2","device_id":"100204d497","channel":2,
            "state":"Contained","manual_isolation_active":True})])
    def recording(cursor,action,body):
        value=insert(cursor,action,body)
        if action=="claim_auxiliary_dispatch":armed[0]=True
        return value
    @contextmanager
    def connected(**kwargs):
        with original(**kwargs) as connection:yield connection
        if armed[0] and not changed[0]:changed[0]=True;change_after_commit()
    if change=="ha_unsent":
        # The selected HA callback truthfully fails before its command request.
        from modules.telemetry import rootline_home_assistant as ha
        monkeypatch.setattr(ha,"send_state",lambda **k:{"status":"home_assistant_command_not_sent",
            "provider":"home_assistant","provider_command_attempted":False,"accepted_unambiguous":False})
    with monkeypatch.context() as scoped:
        scoped.setattr(store,"_insert_managed_event",recording)
        scoped.setattr(bounded,"connect_bounded_rootline_postgres",connected)
        result=advance_auxiliary_execution(eligibility=artifact,store=db,transport=wire.transport,revalidate=lambda _:context)
    if change=="normal":
        assert result["status"]=="auxiliary_on_command_accepted",result
        assert result["execution"]["injector_target"]["target_seconds"]==600
        assert result["execution"]["maximum_duration_seconds"]==600
        stopped=advance_auxiliary_execution(eligibility=None,store=db,transport=wire.transport,
            auxiliary_device_id="FERTILIZER-INJECTION-CH1",stop_for_energy=True)
        assert stopped["status"]=="auxiliary_off_command_accepted",stopped
        assert [r["state"] for r in wire.services]==["ON","OFF"]
        return
    with connect() as c,c.cursor() as cur: debug_rows=store._managed_edge_rows(cur,artifact["execution_id"])
    assert result["status"]=="execution_not_dispatched",[r.get("on_outcome") for r in debug_rows if r.get("on_outcome")]
    assert wire.services==[] and result["hardware_commands"]==0
    with connect() as c,c.cursor() as cur:
        own=store._managed_edge_rows(cur,artifact["execution_id"])
        assert store._verified_not_dispatched(result["execution"],own)
        assert not any(r["action"] in {"claim_auxiliary_off_attempt","contain_auxiliary_device"} for r in own)
        if change=="pump":assert store._auxiliary_containment_state(cur,"FERTILIZER-MIXER-CH2")["contained"]
