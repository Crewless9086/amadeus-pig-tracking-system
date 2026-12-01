"""Typed HA service/report proof: never a controller ACK or physical-state proof."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import time
import pytest
from modules.telemetry import rootline_command_acceptance as ca
from modules.telemetry import rootline_home_assistant as ha
from modules.telemetry import rootline_camp_confirmation as camp

AT = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)

def execution(**extra):
    return {"execution_id":"reported-cycle", "acceptance_mode":ca.MODE,
        "device_id":"100204e9bc", "channel":1, "claimed_at":AT.isoformat(),
        "state":"Active", "on_attempts":1, "stop_mode":"scheduled",
        "maximum_duration_seconds":600, "primary_stop_deadline":(AT+timedelta(seconds=600)).isoformat(),
        "auxiliary_device_id":"FERTILIZER-INJECTION-CH1", **extra}

def reported_receipt(value, state, at=None):
    at = at or AT+timedelta(seconds=1)
    key=value["execution_id"]+(":ON" if state=="ON" else ":OFF:1")
    proof={"version":"rootline_ha_reported_command.v1", "accepted":True,
        "status":"ha_report_confirmed", "device_id":value["device_id"],"channel":value["channel"],
        "state":state,"attempt_id":key,"issued_at":at.isoformat(),
        "expires_at":(at+timedelta(seconds=30)).isoformat(),"consumed_at":at.isoformat(),
        "service_started_at":at.isoformat(),"service_completed_at":(at+timedelta(seconds=1)).isoformat(),
        "reported_at":(at+timedelta(seconds=2)).isoformat(),"report_digest":"a"*64,
        "service_command_attempted":True,"mqtt_retained":False,"physical_state_proof":False,
        "entity_id":"switch.renamed_1","topic":f"cube2ha/switch/{value['device_id']}/toggle_{value['channel']}/state",
        "confirmation_scope":"ha_service_and_addon_report"}
    receipt={"contract_version":ca.RECEIPT,"provider":"home_assistant","accepted_unambiguous":True,
        "provider_command_attempted":True,"status":"accepted","device_id":value["device_id"],
        "channel":value["channel"],"requested_state":state,"entity_id":proof["entity_id"],
        "idempotency_key":key,"command_attempted_at":at.isoformat(),
        "accepted_at":(at+timedelta(seconds=3)).isoformat(),"reported_confirmation":proof,
        "confirmation_scope":proof["confirmation_scope"]}
    receipt["receipt_sha256"]=ca.digest(receipt)
    return receipt

def seal(receipt):
    receipt["receipt_sha256"]=ca.digest({k:v for k,v in receipt.items() if k!="receipt_sha256"})
    return receipt

@pytest.mark.parametrize("state",["ON","OFF"])
def test_distinct_report_proof_never_becomes_controller_ack(state):
    value=execution();receipt=reported_receipt(value,state)
    assert ca.reported_confirmed(receipt,value,state)
    assert ca.command_confirmed(receipt,value,state)
    assert not ca.controller_accepted(receipt,value,state)

@pytest.mark.parametrize("field,bad",[("mqtt_retained",True),("physical_state_proof",True),
    ("service_command_attempted",None),("service_command_attempted",False),("accepted",False),
    ("status","controller_accepted"),("version","rootline_controller_command.v1"),
    ("entity_id","switch.other"),("topic","wrong"),("report_digest","abc"),("channel",True),
    ("device_id","other"),("state","OFF"),("attempt_id","other:ON"),
    ("confirmation_scope","controller_command_response"),("issued_at",None),
    ("consumed_at",None),("service_started_at",None),("service_completed_at",None),("reported_at",None)])
def test_reported_proof_rejects_tampering_even_with_rehashed_outer_receipt(field,bad):
    value=execution();receipt=reported_receipt(value,"ON");receipt["reported_confirmation"][field]=bad
    assert not ca.command_confirmed(seal(receipt),value,"ON")

@pytest.mark.parametrize("field,seconds",[("reported_at",-1),("reported_at",31),
    ("service_completed_at",31),("service_started_at",4),("consumed_at",5),("expires_at",61),
    ("expires_at",-1)])
def test_report_and_service_clocks_are_bounded(field,seconds):
    value=execution();receipt=reported_receipt(value,"ON",AT);receipt["reported_confirmation"][field]=(AT+timedelta(seconds=seconds)).isoformat()
    assert not ca.reported_confirmed(seal(receipt),value,"ON")

def test_old_queue_receipt_and_dual_proof_fail_report_validation():
    value=execution();receipt=reported_receipt(value,"ON");receipt.pop("reported_confirmation")
    assert ca.accepted(seal(receipt),value,"ON") and not ca.command_confirmed(receipt,value,"ON")
    receipt=reported_receipt(value,"ON");receipt["controller_acceptance"]={}
    assert not ca.reported_confirmed(seal(receipt),value,"ON")

def test_reported_auxiliary_completion_accounts_command_interval_only():
    value=execution();value["command_on_receipt"]=reported_receipt(value,"ON")
    off=reported_receipt(value,"OFF",AT+timedelta(seconds=601))
    result=ca.terminal(value,off,now=AT+timedelta(seconds=605),reason="primary_deadline_reached")
    result["command_program_completed"]=True
    assert ca.command_seconds(result)==600 and ca.program_completed(result)
    assert result["shutdown_verified"] is False and result["verified_runtime_seconds"]==0
    assert result["physical_outcome_verified"] is False
    assert result["confirmation_scope"]=="ha_service_and_addon_report"

def test_camp_report_confirmation_preserves_truth_and_confirmation_clock():
    value=execution(auxiliary_device_id=None,zone_id="B12345",planned_runtime_seconds=600)
    value["command_on_receipt"]=reported_receipt(value,"ON")
    assert camp.confirmation(value,{},now=AT) is None
    proof=camp.confirmation(value,{},now=AT+timedelta(seconds=5))
    value["controller_confirmation"]=proof
    assert camp.confirmed(value)
    assert proof["confirmation_source"]=="ha_service_and_addon_report"
    assert proof["physical_state_proof"] is False and "controller_acceptance" not in proof

def test_unknown_off_does_not_close_duty():
    value=execution();receipt=reported_receipt(value,"OFF");receipt["reported_confirmation"]["reported_at"]=None
    with pytest.raises(ValueError,match="command_off_acceptance_missing"):
        ca.terminal(value,seal(receipt))

class Client:
    calls=[]
    failure=None
    capability=True
    def __init__(self, environ):pass
    def __enter__(self):return self
    def __exit__(self,*a):pass
    def states(self):return []
    def request(self,kind,**fields):
        self.calls.append(kind)
        if kind=="config/device_registry/list":return [{"id":"d","identifiers":[["mqtt","100204e9bc"]],"manufacturer":"SONOFF","model":"4CHPROR3"}]
        if kind=="config/entity_registry/list":return [{"entity_id":f"switch.renamed_{n}","platform":"mqtt","unique_id":ha._unique_id("100204e9bc",n),"device_id":"d"} for n in range(1,5)]
        if kind=="mqtt/device/debug_info":return {"entities":[{"entity_id":f"switch.renamed_{n}","discovery_data":{"payload":{"unique_id":ha._unique_id("100204e9bc",n),"platform":"switch","state_topic":f"cube2ha/switch/100204e9bc/toggle_{n}/state","command_topic":f"cube2ha/switch/100204e9bc/toggle_{n}/set","value_template":"{{ value_json.state }}","device":{"identifiers":"100204e9bc","manufacturer":"SONOFF","model":"4CHPROR3"}}}} for n in range(1,5)]}
        if kind=="rootline_observer/snapshot":return {"contract_version":"rootline_sonoff_observation.v1","device_id":"100204e9bc","generated_at":datetime.now(timezone.utc).isoformat(),"controller_availability":{"state":"offline","source":"controller_query_unanswered","checked_at":datetime.now(timezone.utc).isoformat()},"reported_command_capability":{"contract_version":"rootline_ha_reported_command.v1","available":self.capability,"physical_state_proof":False}}
        if kind=="rootline_observer/reported_command":
            now=datetime.now(timezone.utc).isoformat()
            proof={"version":"rootline_ha_reported_command.v1",**fields,"accepted":True,"status":"ha_report_confirmed","service_command_attempted":True,"consumed_at":now,"service_started_at":now,"service_completed_at":now,"reported_at":now,"report_digest":"b"*64,"entity_id":"switch.renamed_1","topic":"cube2ha/switch/100204e9bc/toggle_1/state","mqtt_retained":False,"physical_state_proof":False,"confirmation_scope":"ha_service_and_addon_report"}
            if self.failure:proof.update(self.failure)
            return proof
        raise AssertionError(kind)

ENV={"ROOTLINE_SONOFF_TRANSPORT":"home_assistant","ROOTLINE_HOME_ASSISTANT_ACCEPTANCE_MODE":ca.MODE,"ROOTLINE_HOME_ASSISTANT_COMMAND_PATH":"mqtt_reported"}

def test_selected_report_path_readiness_never_queries_native_lan(monkeypatch):
    monkeypatch.setattr(Client,"calls",[])
    route=ha.read_command_route("100204e9bc",environ=ENV,client_factory=Client)
    assert route["command_route_ready"] and route["controller_availability"]["state"]=="offline"
    assert route["current_outputs_authoritative"] is False
    assert "rootline_observer/query" not in Client.calls
    assert ca.route_valid(route,device_id="100204e9bc",channel=1)

@pytest.mark.parametrize("capability",[False,None])
def test_reported_path_requires_adapter_capability(monkeypatch,capability):
    monkeypatch.setattr(Client,"capability",capability)
    assert not ha.read_command_route("100204e9bc",environ=ENV,client_factory=Client)["command_route_ready"]

def test_send_uses_selected_endpoint_and_typed_proof(monkeypatch):
    monkeypatch.setattr(Client,"calls",[])
    receipt=ha.send_state(environ=ENV,device_id="100204e9bc",channel=1,state="OFF",idempotency_key="reported-cycle:OFF:1",client_factory=Client)
    value=execution(claimed_at=(datetime.now(timezone.utc)-timedelta(seconds=60)).isoformat());assert ca.command_confirmed(receipt,value,"OFF")
    assert not ca.controller_accepted(receipt,value,"OFF")
    assert "rootline_observer/reported_command" in Client.calls and "rootline_observer/command" not in Client.calls

@pytest.mark.parametrize("failure,attempted",[({"accepted":False,"status":"ha_report_unproven","service_command_attempted":False},False),({"accepted":False,"status":"consumed_outcome_unknown","service_command_attempted":None},True),({"mqtt_retained":True},True)])
def test_reported_failure_preserves_unknown_and_known_no_send(monkeypatch,failure,attempted):
    monkeypatch.setattr(Client,"failure",failure)
    result=ha.send_state(environ=ENV,device_id="100204e9bc",channel=1,state="OFF",idempotency_key="reported-cycle:OFF:1",client_factory=Client)
    assert result["accepted_unambiguous"] is False and result["provider_command_attempted"] is attempted

def test_unknown_path_fails_without_io(monkeypatch):
    monkeypatch.setattr(Client,"calls",[])
    result=ha.send_state(environ={**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_PATH":"bad"},device_id="100204e9bc",channel=1,state="OFF",idempotency_key="x:OFF:1",client_factory=Client)
    assert not result["provider_command_attempted"] and not Client.calls


def test_reported_mixer_chain_is_command_credit_not_physical_mixing(monkeypatch):
    from tests import test_rootline_mixer_reservations as fixtures
    from modules.telemetry import rootline_mixer_reservations as mixer
    monkeypatch.setattr(fixtures, "receipt", lambda claim,state,at: reported_receipt(claim,state,at))
    rows=fixtures.chain(at=AT,duration=600)
    result=mixer.project_mixer_sessions(rows,now=AT+timedelta(seconds=700))
    assert result["session_history_valid"]
    assert result["command_accounted_microseconds"]==600_000_000
    assert result["physical_outcome"]=="Unknown"
    terminal_row=rows[-1]
    assert terminal_row["accounted_mixing_seconds"]==0
    assert not ca.controller_accepted(terminal_row["command_off_receipt"],terminal_row,"OFF")


def test_bounded_off_stops_after_first_valid_reported_outcome():
    from modules.telemetry.rootline_controller_shutdown import bounded_off
    value=execution();calls=[]
    def store(action,body):
        assert action=="dispatch_controller_off"
        calls.append(action)
        return reported_receipt(value,"OFF")
    result=bounded_off(value,store,None)
    assert len(calls)==1 and result["commands"]==1
    assert ca.command_confirmed(result["outcomes"][0],value,"OFF")


def test_malformed_report_never_closes_or_credits_an_active_duty():
    value=execution();value["command_on_receipt"]=reported_receipt(value,"ON")
    value["command_on_receipt"]["reported_confirmation"]["mqtt_retained"]=True
    seal(value["command_on_receipt"])
    assert not ca.active_command(value,now=AT+timedelta(seconds=10))
    off=reported_receipt(value,"OFF");off["reported_confirmation"]["mqtt_retained"]=True
    value.update(command_off_receipt=seal(off),command_duty_closed=True,shutdown_verified=False)
    assert not ca.duty_closed(value) and ca.command_seconds(value)==0


@pytest.mark.parametrize("expired", [False, True])
def test_real_websocket_exchange_allows_reported_endpoint_and_rechecks_deadline(expired):
    import asyncio
    calls=[]
    class Socket:
        async def send_json(self,message): calls.append(message)
        async def receive_json(self): return {"id":calls[-1]["id"],"type":"result","success":True,"result":{"typed":"report"}}
        async def close(self): pass
    client=ha.HomeAssistantClient({**ENV,"ROOTLINE_HOME_ASSISTANT_URL":"https://ha.example.test","ROOTLINE_HOME_ASSISTANT_TOKEN":"fixture"})
    client.loop=asyncio.new_event_loop();client.socket=Socket()
    client.deadline=time.monotonic()+15;client.command_deadline=time.monotonic()+(-1 if expired else 10)
    try:
        if expired:
            with pytest.raises(ha.HomeAssistantUnavailable,match="home_assistant_on_deadline_reached"):
                client.request("rootline_observer/reported_command",device_id="100204e9bc")
            assert not calls
        else:
            assert client.request("rootline_observer/reported_command",device_id="100204e9bc")=={"typed":"report"}
            assert calls[0]["type"]=="rootline_observer/reported_command"
    finally: client.close()


def borehole_receipt(value, state, at):
    receipt = reported_receipt(value, state, at)
    receipt["reported_confirmation"]["topic"] = "cube2ha/switch/1002851416/power/state"
    return seal(receipt)


@pytest.mark.parametrize("proof_kind", ["reported", "native"])
@pytest.mark.parametrize("persisted", [True, False])
def test_borehole_confirmed_off_reuses_stored_receipt_or_closes_new_send(proof_kind, persisted):
    from modules.telemetry.rootline_borehole_commissioning import _finish_command_borehole
    from tests.test_rootline_command_mode import receipt as native_receipt
    value = execution(device_id="1002851416", channel=1, auxiliary_device_id=None,
        device_type="borehole_pump", stop_mode="conditions", primary_stop_deadline=None, stop_requested=True)
    make = borehole_receipt if proof_kind == "reported" else lambda v, s, at: native_receipt(v, s, at=at)
    value["command_on_receipt"] = make(value, "ON", AT)
    off = make(value, "OFF", AT+timedelta(minutes=10))
    attempts = [{"attempt": 1, "outcome": off}] if persisted else []
    writes, sends = [], []
    def store(action, body):
        if action == "load_borehole_off_attempts":return attempts
        if action == "dispatch_controller_off":
            assert not attempts
            result = body["dispatch"](1)
            attempts.append({"attempt": 1, "outcome": result})
            return result
        assert action == "record_borehole_completed"
        writes.append(body)
        return {"success": True}
    class Transport:
        def set_state(self, **kwargs):
            sends.append(kwargs)
            assert kwargs["state"] == "OFF"
            return off
    result = _finish_command_borehole(value, store, Transport(), now=AT+timedelta(minutes=11))
    assert result["status"] == "borehole_off_command_accepted"
    assert result["hardware_commands"] == len(sends) == int(not persisted) and len(writes) == 1
    assert ca.duty_closed(writes[0]) and writes[0]["shutdown_verified"] is False
    assert writes[0]["command_off_receipt"] == off
    assert ca.controller_accepted(off, value, "OFF") is (proof_kind == "native")


@pytest.mark.parametrize("fault", ["retained", "malformed", "queue_only", "stale", "wrong_attempt"])
def test_borehole_invalid_reported_off_keeps_shutdown_duty_open(fault):
    from modules.telemetry.rootline_borehole_commissioning import _finish_command_borehole
    value = execution(device_id="1002851416", channel=1, auxiliary_device_id=None,
        device_type="borehole_pump", stop_mode="conditions", primary_stop_deadline=None)
    off = borehole_receipt(value, "OFF", AT+timedelta(minutes=10))
    if fault == "retained":off["reported_confirmation"]["mqtt_retained"] = True
    elif fault == "malformed":off["reported_confirmation"]["reported_at"] = None
    elif fault == "stale":off["reported_confirmation"]["reported_at"] = AT.isoformat()
    elif fault == "wrong_attempt":off["reported_confirmation"]["attempt_id"] = "other:OFF:1"
    else:off.pop("reported_confirmation")
    seal(off)
    actions = []
    def store(action, body):
        actions.append(action)
        if action == "load_borehole_off_attempts":return [{"attempt": 1, "outcome": off}]
        if action == "dispatch_controller_off":
            return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_retry_not_due"}
        assert action == "contain_borehole" and body["command_duty_closed"] is False
        return {"success": True}
    result = _finish_command_borehole(value, store, object(), now=AT+timedelta(minutes=11))
    assert result["status"] == "borehole_off_command_unknown"
    assert "contain_borehole" in actions and "record_borehole_completed" not in actions


def test_borehole_reported_off_completion_persistence_failure_remains_unproven():
    from modules.telemetry.rootline_borehole_commissioning import _finish_command_borehole
    value = execution(device_id="1002851416", auxiliary_device_id=None, stop_mode="conditions", primary_stop_deadline=None)
    off = borehole_receipt(value, "OFF", AT+timedelta(minutes=10))
    def store(action, body):
        if action == "load_borehole_off_attempts":return [{"outcome": off}]
        assert action == "record_borehole_completed"
        return {"success": False}
    result = _finish_command_borehole(value, store, object(), now=AT+timedelta(minutes=11))
    assert result["status"] == "borehole_command_completion_persistence_unproven"
    assert result["execution"] == value and not result.get("command_duty_closed")


@pytest.mark.parametrize("proof_kind", ["reported", "native", "legacy_observer"])
def test_camp_started_notification_recovers_once_for_each_confirmation_type(proof_kind):
    from tests.test_rootline_command_mode import receipt as native_receipt, confirm_fixture
    from tests.test_rootline_visible_operation import Events
    from modules.oom_sakkie.rootline_transition_notifications import transition, recover_transition_notifications
    value = execution(auxiliary_device_id=None, zone_id="B12345", planned_runtime_seconds=600,
        action="mark_active", event_id="typed-camp-start")
    value["command_on_receipt"] = (reported_receipt(value, "ON", AT) if proof_kind == "reported"
        else native_receipt(value, "ON", at=AT, controller=proof_kind == "native"))
    if proof_kind == "legacy_observer":confirm_fixture(value, at=AT+timedelta(seconds=5))
    else:value["controller_confirmation"] = camp.confirmation(value, {}, now=AT+timedelta(seconds=5))
    assert camp.confirmed(value)
    state, payload = transition(value)
    assert state == "Started"
    seconds = 2 if proof_kind == "reported" else 5 if proof_kind == "legacy_observer" else 0
    assert payload["notification_observed_at"] == (AT+timedelta(seconds=seconds)).isoformat()
    assert payload["primary_stop_deadline"] == value["primary_stop_deadline"]
    events = Events([value]); sends = []
    def notify(state, body, **kwargs):
        sends.append((state, body["notification_identity"]))
        return {"provider_delivery_confirmed": True, "provider_message_id": "one", "telegram_sends": 1}
    first = recover_transition_notifications(owner_user_id="42", chat_id="42", notify=notify, now=AT+timedelta(seconds=10), store=events.store)
    replay = recover_transition_notifications(owner_user_id="42", chat_id="42", notify=notify, now=AT+timedelta(seconds=11), store=events.store)
    assert first["notification_count"] == 1 and replay["telegram_sends"] == 0
    assert sends == [("Started", value["execution_id"]+":Started")]


def test_invalid_typed_camp_confirmation_never_promotes_started_notice():
    from modules.oom_sakkie.rootline_transition_notifications import transition
    value = execution(auxiliary_device_id=None, zone_id="B12345", planned_runtime_seconds=600,
        action="mark_active", event_id="invalid-typed-camp-start")
    value["command_on_receipt"] = reported_receipt(value, "ON", AT)
    value["controller_confirmation"] = camp.confirmation(value, {}, now=AT+timedelta(seconds=5))
    value["controller_confirmation"]["reported_confirmation"]["mqtt_retained"] = True
    seal(value["command_on_receipt"])
    proof = value["controller_confirmation"]
    proof["confirmation_sha256"] = ca.digest({k:v for k,v in proof.items() if k != "confirmation_sha256"})
    assert not camp.confirmed(value)
    assert transition(value)[0] == "Requested"
