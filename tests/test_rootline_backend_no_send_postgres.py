"""Backend-certified no-send retirement on the existing canonical rail."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import pytest
from tests.test_rootline_mixer_reservations_postgres import db, schema, URL, connect, seed, store, Wire, advance_auxiliary_execution
from tests.test_rootline_mixer_reservations import chain, event
pytestmark=pytest.mark.skipif(not URL,reason="explicit assigned disposable database required")


def failed():
    claim={k:v for k,v in chain(at=datetime.now(timezone.utc)-timedelta(minutes=2))[0].items() if k not in ("action","event_id")}
    claim.update(execution_id="SYNTHETIC-INJECTOR-NOSEND",auxiliary_device_id="FERTILIZER-INJECTION-CH1",
        device_type="fertilizer_injection_valve",channel=1,provider_capacity_permit="home_assistant:synthetic",
        zone_execution_id="SYNTHETIC-PARENT",pulse_number=1,phase_number=1)
    result={"status":"home_assistant_command_not_sent","provider":"home_assistant",
        "provider_command_attempted":False,"accepted_unambiguous":False}
    return [event("claim_auxiliary_before_on",claim),event("claim_auxiliary_dispatch",claim),
        event("record_auxiliary_on_outcome",{**claim,"on_outcome":result}),
        event("claim_auxiliary_off_attempt",{"execution_id":claim["execution_id"],"attempt":1}),
        event("contain_auxiliary_device",{**claim,"state":"Contained","containment_reason":"off_command_failed_or_unknown"})]


def test_backend_no_send_retires_without_off_and_fences_stale_off_and_containment(db,monkeypatch):
    rows=failed();seed(rows);wire=Wire(monkeypatch,reported=True)
    result=advance_auxiliary_execution(eligibility=None,store=db,transport=wire.transport,auxiliary_device_id="FERTILIZER-INJECTION-CH1")
    assert result["status"]=="execution_not_dispatched",result
    terminal=result["execution"]
    assert store._verified_not_dispatched(terminal,rows+[terminal])
    assert terminal["shutdown_verified"] is False and terminal["objective_satisfied"] is False
    assert wire.services==[]
    off=store._dispatch_auxiliary_off_edge({"execution_id":rows[0]["execution_id"],"attempt":2,"dispatch":lambda:pytest.fail("retired execution must not send OFF")})
    assert off["provider_command_attempted"] is False
    with connect() as c,c.cursor() as cur:
        assert not store._auxiliary_containment_state(cur,"FERTILIZER-INJECTION-CH1")["contained"]
        assert not store._shared_fertilizer_pump_busy(cur,{"auxiliary_device_id":"FERTILIZER-INJECTION-CH1","execution_id":"NEW"})
    held=store._guarded_managed_transition("contain_auxiliary_device",{**rows[0],"state":"Contained","containment_reason":"off_command_failed_or_unknown"})
    assert not held.get("created"),held
    assert not store._retire_controller_not_sent(rows[0])["created"]


@pytest.mark.parametrize("mutation",["attempted","zero","timestamp","accepted","active","manual","wrong_channel","wrong_parent","wrong_pulse","contradictory_response","missing_dispatch"])
def test_backend_no_send_rejects_ambiguous_or_conflicting_history(db,mutation):
    rows=failed()
    if mutation in {"attempted","zero","timestamp","accepted"}:
        body=deepcopy(rows[2]);body.pop("event_id");body.pop("action")
        body["on_outcome"].update({"attempted":{"provider_command_attempted":True},"zero":{"provider_command_attempted":0},
            "timestamp":{"command_attempted_at":datetime.now(timezone.utc).isoformat()},"accepted":{"accepted_unambiguous":True}}[mutation])
        rows[2]=event("record_auxiliary_on_outcome",body)
    elif mutation=="active": rows.append(event("mark_auxiliary_active",{**rows[0],"state":"Active"}))
    elif mutation=="manual": rows[-1]=event("contain_auxiliary_device",{**rows[0],"manual_off_active":True})
    elif mutation=="wrong_channel": rows[-1]=event("contain_auxiliary_device",{**rows[0],"channel":2})
    elif mutation in {"wrong_parent","wrong_pulse"}:
        rows[1]=event("claim_auxiliary_dispatch",{**rows[0],**({"zone_execution_id":"OTHER"} if mutation=="wrong_parent" else {"pulse_number":2})})
    elif mutation=="contradictory_response":
        rows[2]=event("record_auxiliary_on_outcome",{**rows[0],"on_outcome":{**rows[2]["on_outcome"],"controller_response":{"accepted":True}}})
    else: rows.pop(1)
    seed(rows)
    assert not store._retire_controller_not_sent(rows[0]).get("success")


from tests.test_rootline_active_supervision import reports


def test_retired_no_send_is_not_delivery_and_fresh_two_ten_minute_pulses_fit_parent(db,monkeypatch,reports):
    from tests.test_rootline_injector_two_cycle import Rig
    from modules.telemetry.rootline_owner_auxiliary_policy import owner_injection_policy
    from modules.telemetry.rootline_command_acceptance import program_completed,command_seconds
    # Retirement uses real PostgreSQL. The subsequent minute scheduler uses its
    # existing deterministic clock/wire fixture, real eligibility and coordinator.
    rig=Rig(monkeypatch,database_cost=0,preparation_cost=0,receipt_cost=0)
    parent=deepcopy(rig.store.active)
    rows=failed()
    for index,row in enumerate(rows):
        if row.get("auxiliary_device_id"):
            body={k:v for k,v in row.items() if k not in ("action","event_id")}
            body.update(zone_execution_id=parent["execution_id"],**{k:parent[k] for k in ("zone_id","job_id","job_sha256","segment_identity")})
            rows[index]=event(row["action"],body)
    seed(rows)
    retired=store._retire_controller_not_sent(rows[0]);assert retired["success"]
    rig.store.rows += rows+[retired["execution"]]
    rig.env["ROOTLINE_FERTILIZER_MIXING_ENABLED"]="true"
    original=rig.evidence
    def evidence(**kwargs):
        packet=original(**kwargs)
        context=packet["auxiliary_contexts"]["FERTILIZER-INJECTION-CH1"]
        context["injection_policy"]=owner_injection_policy({"devices":{"injection":{"fields":{
            "pulse_minutes":10,"pulses_per_60_minutes":2,"inject_camp_a":True,"inject_camp_b":True,
            "inject_camp_c":True,"inject_camp_e":True}}}},now=rig.now)
        # A continuously ready mixer must not take either injection window.
        packet["irrigation_auxiliary_tasks"].insert(0,{
            "auxiliary_device_id":"FERTILIZER-MIXER-CH2","device_type":"fertilizer_mixer",
            "decision":"Run now","planned_seconds":600})
        return packet
    rig.evidence=evidence
    results=[]
    for _ in range(40):
        results.append(rig.cycle()[0])
        complete=[r for r in rig.store.rows if r.get("action")=="record_auxiliary_completed"
            and r.get("auxiliary_device_id")=="FERTILIZER-INJECTION-CH1" and program_completed(r)]
        if len(complete)==2:break
        tick=rig.now.replace(second=0,microsecond=0)+timedelta(minutes=1)
        rig.advance((tick-rig.now).total_seconds())
    assert len(complete)==2,[r.get("managed_device_result",{}).get("auxiliary_admission_rejections") for r in results[:3]]
    assert [r["state"] for r in rig.commands]==["ON","OFF","ON","OFF"]
    assert all(r["maximum_duration_seconds"]==600 and command_seconds(r)>=600 for r in complete)
    assert len({r["execution_id"] for r in complete})==2
    assert [r["pulse_number"] for r in complete]==[1,2]
    assert all(r["execution_id"]!=rows[0]["execution_id"] for r in complete)
    assert rig.store.active["primary_stop_deadline"]==parent["primary_stop_deadline"]
