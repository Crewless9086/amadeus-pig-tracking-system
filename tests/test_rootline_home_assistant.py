import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from modules.telemetry import rootline_home_assistant as ha
from modules.telemetry.rootline_ifttt_transport import RootlineIFTTTTransport

NOW = datetime(2026, 11, 21, 16, tzinfo=timezone.utc)
ENV = {"ROOTLINE_SONOFF_TRANSPORT": "home_assistant",
       "ROOTLINE_HOME_ASSISTANT_URL": "https://ha.example.test",
       "ROOTLINE_HOME_ASSISTANT_TOKEN": "test-secret"}


def fixture(device_id="100204e9bc"):
    devices = [{"id": "registry-device", "identifiers": [["mqtt", device_id]],
                "manufacturer": "SONOFF", "model": ha.MODELS[device_id], "sw_version": "3.8.2"}]
    channels = range(1, 2 if device_id == "1002851416" else 5)
    entities = [{"entity_id": f"switch.renamed_{channel}", "platform": "mqtt",
        "unique_id": ha._unique_id(device_id, channel), "device_id": "registry-device"}
        for channel in channels]
    states = [{"entity_id": row["entity_id"], "state": "off", "last_reported": NOW.isoformat()}
              for row in entities]
    return devices, entities, states


def debug_fixture():
    devices, entities, states = fixture()
    debug = {"entities": []}
    for channel, entity in enumerate(entities, 1):
        topic = f"cube2ha/switch/100204e9bc/toggle_{channel}/state"
        availability = "cube2ha/100204e9bc/availability"
        message = {"topic": topic, "retain": False, "time": NOW.isoformat(), "payload": '{"state":"OFF"}'}
        debug["entities"].append({"entity_id": entity["entity_id"],
            "discovery_data": {"payload": {"unique_id": entity["unique_id"], "platform": "switch",
                "state_topic": topic, "command_topic": topic[:-5] + "set",
                "availability_topic": availability, "value_template": "{{ value_json.state }}",
                "device": {"identifiers": "100204e9bc", "manufacturer": "SONOFF", "model": "4CHPROR3"}}},
            "subscriptions": [{"topic": topic, "messages": [message]},
                {"topic": availability, "messages": [{"topic": availability, "retain": True,
                    "time": NOW.isoformat(), "payload": '{"online":true}'}]}],
            "transmitted": []})
    return devices, entities, states, debug


class HomeAssistantTests(unittest.TestCase):
    def test_nonretained_report_remains_unproven_hardware_origin(self):
        snap = ha.mqtt_snapshot("100204e9bc", *debug_fixture(), now=NOW)
        self.assertTrue(snap["mqtt_reports_fresh"])
        self.assertFalse(snap["current_outputs_authoritative"])
        self.assertEqual(snap["retrieved_at"], NOW.isoformat())
        self.assertFalse(snap["actuation_configuration_safe"])

    def test_retained_transmitted_stale_future_and_conflicting_reports_fail(self):
        for fault in ("retained", "transmitted", "stale", "future", "conflict", "offline", "wrong_topic"):
            devices, entities, states, debug = debug_fixture()
            entity = debug["entities"][0]
            messages = entity["subscriptions"][0]["messages"]
            if fault == "retained": messages[0]["retain"] = True
            if fault == "transmitted":
                entity["transmitted"] = [entity["subscriptions"][0]]
                entity["subscriptions"][0]["messages"] = []
            if fault == "stale": messages[0]["time"] = (NOW-timedelta(minutes=6)).isoformat()
            if fault == "future": messages[0]["time"] = (NOW+timedelta(seconds=1)).isoformat()
            if fault == "conflict": messages.append({**messages[0], "payload": '{"state":"ON"}'})
            if fault == "offline": entity["subscriptions"][1]["messages"][0]["payload"] = '{"online":false}'
            if fault == "wrong_topic": messages[0]["topic"] += "/wrong"
            with self.subTest(fault=fault):
                snap = ha.mqtt_snapshot("100204e9bc", devices, entities, states, debug, now=NOW)
                self.assertFalse(snap["current_outputs_authoritative"])
                self.assertIsNone(snap["retrieved_at"])

    def test_discovery_topic_cannot_redirect_control_binding(self):
        devices, entities, states, debug = debug_fixture()
        debug["entities"][0]["discovery_data"]["payload"]["command_topic"] = "other/device/set"
        with self.assertRaises(ha.HomeAssistantUnavailable):
            ha.mqtt_snapshot("100204e9bc", devices, entities, states, debug, now=NOW)

    def observer_envelope(self):
        return {"contract_version": "rootline_sonoff_observation.v1", "device_id": "100204e9bc",
            "model": "4CHPROR3", "uiid": 4, "control_commands": 0, "maximum_age_seconds": 60,
            "source_authentication": "unauthenticated_sonoff_lan_protocol", "observer_epoch": "a" * 32,
            "generation": "test-generation", "qualification_id": "test-qualification", "generated_at": NOW.isoformat(),
            "channels": [{"channel": channel, "state": "OFF", "fresh": True, "received_at": NOW.isoformat(),
                "age_seconds": 0, "source": "query", "sequence_kind": "request_echo", "sequence": "1795286400000",
                "report_digest": "b" * 64} for channel in range(1, 5)]}

    def test_observer_requires_exact_qualification_and_original_receipts(self):
        import json
        devices, entities, _ = fixture()
        envelope = self.observer_envelope()
        snap = ha.observer_snapshot("100204e9bc", devices, entities, envelope, now=NOW, environ=ENV)
        self.assertFalse(snap["current_outputs_authoritative"])
        self.assertEqual(snap["device_uiid"], 4)
        source = {**ENV, "ROOTLINE_HOME_ASSISTANT_OBSERVER_BINDINGS": json.dumps({"100204e9bc": {
            "generation": "test-generation", "qualification_id": "test-qualification"}})}
        snap = ha.observer_snapshot("100204e9bc", devices, entities, envelope, now=NOW, environ=source)
        self.assertTrue(snap["current_outputs_authoritative"])
        self.assertEqual(snap["retrieved_at"], NOW.isoformat())
        envelope["channels"][0]["received_at"] = (NOW-timedelta(seconds=61)).isoformat()
        snap = ha.observer_snapshot("100204e9bc", devices, entities, envelope, now=NOW, environ=source)
        self.assertFalse(snap["current_outputs_authoritative"])
        self.assertIsNone(snap["retrieved_at"])

    def test_observer_wrong_identity_channel_clock_or_uiid_is_rejected(self):
        devices, entities, _ = fixture()
        for fault in ("device_id", "uiid", "clock", "duplicate"):
            envelope = self.observer_envelope()
            if fault == "device_id": envelope["device_id"] = "100204d497"
            if fault == "uiid": envelope["uiid"] = 9
            if fault == "clock": envelope["generated_at"] = (NOW+timedelta(seconds=1)).isoformat()
            if fault == "duplicate": envelope["channels"][0]["channel"] = 2
            with self.subTest(fault=fault), self.assertRaises(ha.HomeAssistantUnavailable):
                ha.observer_snapshot("100204e9bc", devices, entities, envelope, now=NOW, environ=ENV)

    def test_backend_query_refresh_requires_existing_qualification_and_enablement(self):
        import json
        from copy import deepcopy
        devices, entities, _ = fixture()
        fresh = self.observer_envelope()
        stale = deepcopy(fresh)
        for row in stale["channels"]:
            row.update(fresh=False, state="Unknown", age_seconds=70,
                received_at=(NOW-timedelta(seconds=70)).isoformat())
        for qualified, enabled in ((False, True), (True, False), (True, True)):
            calls = []
            class Client:
                def __init__(self, _): pass
                def __enter__(self): return self
                def __exit__(self, *_): pass
                def request(self, kind, **fields):
                    calls.append(kind)
                    if kind == "config/device_registry/list": return devices
                    if kind == "config/entity_registry/list": return entities
                    if kind == "rootline_observer/snapshot": return stale
                    if kind == "rootline_observer/query": return fresh
                    raise AssertionError(kind)
            source = {**ENV, "ROOTLINE_HOME_ASSISTANT_OBSERVER_QUERY_ENABLED": str(enabled).lower()}
            if qualified:
                source["ROOTLINE_HOME_ASSISTANT_OBSERVER_BINDINGS"] = json.dumps({"100204e9bc": {
                    "generation": "test-generation", "qualification_id": "test-qualification"}})
            value = ha.read_registered_device("100204e9bc", environ=source, now=NOW, client_factory=Client)
            self.assertEqual(calls.count("rootline_observer/query"), int(qualified and enabled))
            self.assertEqual(value["current_outputs_authoritative"], qualified and enabled)

    def test_default_and_invalid_selection(self):
        self.assertFalse(ha.selected({}))
        with self.assertRaises(ha.HomeAssistantUnavailable):
            ha.selected({"ROOTLINE_SONOFF_TRANSPORT": "typo"})

    def test_reject_credentials_and_untrusted_endpoint_shapes(self):
        for url in ("http://ha.test", "https://user:password@ha.test", "https://ha.test/path", "https://ha.test?x=1"):
            with self.subTest(url=url), self.assertRaises(ha.HomeAssistantUnavailable):
                ha.configuration({**ENV, "ROOTLINE_HOME_ASSISTANT_URL": url})

    def test_entity_names_are_resolved_by_exact_unique_id(self):
        devices, entities, _ = fixture()
        self.assertEqual(ha.bind_entities("100204e9bc", devices, entities)[1][1], "switch.renamed_1")
        entities[0]["device_id"] = "wrong-device"
        with self.assertRaises(ha.HomeAssistantUnavailable):
            ha.bind_entities("100204e9bc", devices, entities)

    def test_duplicate_and_wrong_model_fail_closed(self):
        devices, entities, _ = fixture()
        with self.assertRaises(ha.HomeAssistantUnavailable):
            ha.bind_entities("100204e9bc", devices, entities + [entities[0]])
        devices[0]["model"] = "MINIR4"
        with self.assertRaises(ha.HomeAssistantUnavailable):
            ha.bind_entities("100204e9bc", devices, entities)

    def test_fresh_ha_cache_is_not_hardware_proof(self):
        snap = ha.normalize_snapshot("100204e9bc", *fixture(), now=NOW)
        self.assertTrue(snap["entity_reports_fresh"])
        self.assertFalse(snap["current_outputs_authoritative"])
        self.assertEqual(snap["online"], "Unknown")
        self.assertFalse(snap["actuation_configuration_safe"])

    def test_stale_future_or_missing_report_never_retimestamped(self):
        for clock in (None, (NOW-timedelta(hours=1)).isoformat(), (NOW+timedelta(seconds=1)).isoformat()):
            devices, entities, states = fixture()
            for row in states:
                row["last_reported"] = clock
                row["last_updated"] = NOW.isoformat()
            snap = ha.normalize_snapshot("100204e9bc", devices, entities, states, now=NOW)
            self.assertFalse(snap["entity_reports_fresh"])
            self.assertFalse(snap["current_outputs_authoritative"])
            self.assertEqual(snap["channels"][0]["observed_at"], clock)

    def test_transport_selection_never_falls_back_to_ewelink(self):
        transport = RootlineIFTTTTransport(token_store=None, environ=ENV,
            readback=lambda **_: self.fail("legacy readback used"))
        with patch.object(ha, "read_registered_device", return_value=ha.normalize_snapshot("100204e9bc", *fixture(), now=NOW)):
            self.assertFalse(transport.read_output_state(device_id="100204e9bc", channel=1)["authoritative"])
        with patch.object(ha, "send_state") as send:
            result = transport.set_state(device_id="100204e9bc", channel=1, state="ON", idempotency_key="EXEC:ON")
            self.assertFalse(result["provider_command_attempted"])
            send.assert_not_called()

    def test_off_send_failure_is_not_retried(self):
        devices, entities, _ = fixture()
        calls = []
        class Client:
            def __init__(self, _): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def request(self, kind, **fields):
                calls.append((kind, fields))
                if kind == "config/device_registry/list": return devices
                if kind == "config/entity_registry/list": return entities
                if kind == "mqtt/device/debug_info": return debug_fixture()[3]
                raise TimeoutError("secret transport detail")
        result = ha.send_state(environ=ENV, device_id="100204e9bc", channel=1,
                               state="OFF", client_factory=Client)
        self.assertEqual(result["status"], "provider_outcome_ambiguous")
        self.assertTrue(result["provider_command_attempted"])
        self.assertEqual(len([c for c in calls if c[0] == "rootline_observer/command"]), 1)
        self.assertNotIn("secret", repr(result))
        self.assertEqual(result["diagnostic"]["phase"], "command_request")
        self.assertEqual(result["diagnostic"]["category"], "timeout")
        self.assertEqual((calls[-1][1]["device_id"], calls[-1][1]["channel"], calls[-1][1]["state"]), ("100204e9bc", 1, "OFF"))

if __name__ == "__main__": unittest.main()


class BackendEdgeTests(unittest.TestCase):
    def test_borehole_refreshes_at_consumer_age_without_retimestamping(self):
        import json
        from copy import deepcopy
        devices, entities, _ = fixture("1002851416")
        for age, expected in ((0, 0), (30, 0), (31, 1), (60, 1)):
            envelope = HomeAssistantTests().observer_envelope()
            envelope.update(device_id="1002851416", model="MINIR4", uiid=138)
            envelope["channels"] = envelope["channels"][:1]
            envelope["channels"][0].update(age_seconds=age, received_at=(NOW-timedelta(seconds=age)).isoformat())
            fresh = deepcopy(envelope)
            fresh["channels"][0].update(age_seconds=0, received_at=NOW.isoformat())
            calls = []
            class Client:
                def __init__(self, _): pass
                def __enter__(self): return self
                def __exit__(self, *_): pass
                def request(self, kind, **fields):
                    calls.append(kind)
                    return {"config/device_registry/list": devices, "config/entity_registry/list": entities,
                        "rootline_observer/snapshot": envelope, "rootline_observer/query": fresh}[kind]
            env = {**ENV, "ROOTLINE_HOME_ASSISTANT_OBSERVER_QUERY_ENABLED": "true",
                "ROOTLINE_HOME_ASSISTANT_OBSERVER_BINDINGS": json.dumps({"1002851416": {
                    "generation":"test-generation", "qualification_id":"test-qualification"}})}
            result = ha.read_registered_device("1002851416", environ=env, now=NOW, client_factory=Client)
            with self.subTest(age=age):
                self.assertEqual(calls.count("rootline_observer/query"), expected)
                self.assertEqual(result["retrieved_at"], (NOW if expected else NOW-timedelta(seconds=age)).isoformat())

    def test_low_level_on_requires_final_finite_unexpired_guard_after_preparation(self):
        devices, entities, _, debug = debug_fixture()
        for deadline, accepted in ((None, False), (True, False), (float("nan"), False),
                (float("inf"), False), (999, False), (1000, False), (1001, True)):
            calls = []
            class Client:
                def __init__(self, _): pass
                def __enter__(self): return self
                def __exit__(self, *_): pass
                def request(self, kind, **fields):
                    calls.append(kind)
                    return {"config/device_registry/list": devices, "config/entity_registry/list": entities,
                        "mqtt/device/debug_info": debug, "rootline_observer/command": {}}[kind]
            def guard():
                self.assertEqual(calls, ["config/device_registry/list", "config/entity_registry/list", "mqtt/device/debug_info"])
                return deadline
            with patch.object(ha.time, "monotonic", return_value=1000):
                result = ha.send_state(environ=ENV, device_id="100204e9bc", channel=1, state="ON",
                    on_guard=None if deadline is None else guard, client_factory=Client)
            with self.subTest(deadline=deadline):
                self.assertEqual(result["provider_command_attempted"], accepted)
                self.assertEqual(calls.count("rootline_observer/command"), int(accepted))

    def test_only_exact_fresh_owned_borehole_can_prepare_on_guard(self):
        from copy import deepcopy
        from modules.telemetry import rootline_ifttt_transport as transport_module
        from modules.telemetry.rootline_device_registry import find_device_contract
        from modules.telemetry import rootline_ewelink_request_budget as budget
        from modules.telemetry import rootline_cycle_budget as cycle
        class Clock(datetime):
            value = NOW
            @classmethod
            def now(cls, tz=None): return cls.value
        duty = {"contract_version":"rootline_borehole_runtime_eligibility.v5", "stop_mode":"conditions",
            "device_key":"ewelink:ewelink_owner_account:1002851416:1", "device_id":"1002851416",
            "channel":1, "auxiliary_device_id":"BOREHOLE-1-MINI-R4-CH1", "requested_seconds":None,
            "native_fail_stop_seconds":0, "state":"claimed", "on_attempts":0,
            "execution_id":"ROOTLINE-BOREHOLE-TEST", "operation":"command_off_to_on",
            "claimed_at":NOW.isoformat(), "primary_stop_deadline":None, "native_fail_stop_deadline":None,
            "provider_capacity_permit":"home_assistant:"+"a"*64,
            "condition_evidence":{"event_id":"condition-proof", "assessed_at":NOW.isoformat(),
                "start_eligible":True,"stop_required":False,"protection_safe":True},
            "energy_context":{"observed_at":NOW.isoformat(),"battery_soc_pct":57,"solar_power_w":0,
                "grid_power_w":0,"load_power_w":1000,"battery_power_w":1254}}
        snapshot = {"device_id":"1002851416", "device_model":"MINIR4", "device_uiid":138,
            "current_outputs_authoritative":True,"observer_qualified":True,
            "freshness_clock_source":"sonoff_original_observation", "retrieved_at":NOW.isoformat(),
            "online":True,"observation_fresh":True,"provider_control_calls":0,"response_digest":"b"*64,
            "channels":[{"channel":1,"output_state":"OFF","native_auto_off_enabled":False}]}
        contract = find_device_contract("1002851416", 1)
        transport = RootlineIFTTTTransport(token_store=None, environ={**ENV, contract["authority_flag"]:"true"})
        for fault in (None,"old_claim","future_claim","deadline","adoption","wrong_permit","rain","protection",
                "low_power","sunshine","sunshine_above_reference","high_pv_low_power",
                "stale_power","unknown_timer","unqualified","stale_output","on_output"):
            item, snap = deepcopy(duty), deepcopy(snapshot)
            if fault == "old_claim": item["claimed_at"]=(NOW-timedelta(seconds=31)).isoformat()
            if fault == "future_claim": item["claimed_at"]=(NOW+timedelta(seconds=1)).isoformat()
            if fault == "deadline": item["primary_stop_deadline"]=NOW.isoformat()
            if fault == "adoption": item["operation"]="adopt_observed_on"
            if fault == "wrong_permit": item["provider_capacity_permit"]="unbound"
            if fault == "rain": item["condition_evidence"]["stop_required"]=True
            if fault == "protection": item["condition_evidence"]["protection_safe"]=False
            if fault == "low_power": item["energy_context"]["battery_soc_pct"]=30
            if fault == "sunshine": item["energy_context"]["solar_power_w"]=1500
            if fault == "sunshine_above_reference": item["energy_context"]["solar_power_w"]=6000
            if fault == "high_pv_low_power":
                item["energy_context"].update(battery_soc_pct=30, solar_power_w=6000)
            if fault == "stale_power": item["energy_context"]["observed_at"]=(NOW-timedelta(minutes=16)).isoformat()
            if fault == "unknown_timer": snap["channels"][0]["native_auto_off_enabled"]="Unknown"
            if fault == "unqualified": snap["observer_qualified"]=False
            if fault == "stale_output": snap["retrieved_at"]=(NOW-timedelta(seconds=31)).isoformat()
            if fault == "on_output": snap["channels"][0]["output_state"]="ON"
            with self.subTest(fault=fault), patch.object(transport_module,"datetime",Clock), \
                    patch.object(budget,"current_duty",return_value=item), \
                    patch.object(cycle,"on_deadline",return_value=1010), \
                    patch.object(transport_module.time,"monotonic",return_value=1000), \
                    patch.object(transport,"_snapshot",return_value=snap):
                Clock.value=NOW
                # Approved hybrid rule: household PV alone cannot veto owned fresh AC.
                if fault not in (None,"sunshine","sunshine_above_reference"):
                    with self.assertRaises(ValueError):
                        transport._home_assistant_borehole_on_guard(contract,"1002851416",1,item["execution_id"]+":ON")
                else:
                    guard=transport._home_assistant_borehole_on_guard(contract,"1002851416",1,item["execution_id"]+":ON")
                    self.assertEqual(guard(),1010)
                    Clock.value=NOW+timedelta(seconds=31)
                    with self.assertRaises(ValueError): guard()


class FinalSendTimingTests(unittest.TestCase):
    def test_delayed_attempt_callback_cannot_send_past_admission(self):
        devices, entities, _, debug = debug_fixture()
        now, calls = [1000.0], []
        class Client:
            def __init__(self, _): self.deadline=1015
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def request(self, kind, **fields):
                calls.append(kind)
                return {"config/device_registry/list":devices,"config/entity_registry/list":entities,
                    "mqtt/device/debug_info":debug,"rootline_observer/command":{}}[kind]
        def attempt(): now[0]=1002
        with patch.object(ha.time,"monotonic",side_effect=lambda:now[0]):
            result=ha.send_state(environ=ENV,device_id="100204e9bc",channel=1,state="ON",
                on_guard=lambda:1001,network_attempt=attempt,client_factory=Client)
        self.assertFalse(result["provider_command_attempted"])
        self.assertNotIn("rootline_observer/command",calls)

    def test_on_client_budget_is_clamped_to_original_final_deadline(self):
        devices, entities, _, debug = debug_fixture()
        class Client:
            def __init__(self, _): self.deadline=1015
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def request(inner,kind,**fields):
                if kind=="rootline_observer/command":
                    self.assertEqual(inner.deadline,1001)
                    self.assertEqual(inner.command_deadline,1001)
                return {"config/device_registry/list":devices,"config/entity_registry/list":entities,
                    "mqtt/device/debug_info":debug,"rootline_observer/command":{}}[kind]
        deadlines=iter([1001,1004])
        with patch.object(ha.time,"monotonic",return_value=1000):
            result=ha.send_state(environ=ENV,device_id="100204e9bc",channel=1,state="ON",
                on_guard=lambda:next(deadlines),client_factory=Client)
        self.assertTrue(result["provider_command_attempted"])

    def test_actual_exchange_rechecks_deadline_before_socket_send(self):
        import asyncio
        calls=[]
        class Socket:
            async def send_json(self, message): calls.append(message)
        client=ha.HomeAssistantClient(ENV)
        client.loop=asyncio.new_event_loop()
        client.socket=Socket()
        client.deadline=ha.time.monotonic()+15
        client.command_deadline=ha.time.monotonic()-1
        try:
            with self.assertRaises(ha.HomeAssistantUnavailable):
                client.request("rootline_observer/command",domain="switch",service="turn_on",target={"entity_id":"switch.synthetic"})
            self.assertEqual(calls,[])
        finally: client.close()


class PostCommandEvidenceTests(unittest.TestCase):
    def test_pre_command_fresh_state_never_proves_command_effect(self):
        import json
        from copy import deepcopy
        devices, entities, _ = fixture()
        fresh = HomeAssistantTests().observer_envelope()
        old = deepcopy(fresh)
        for row in old["channels"]:
            row.update(received_at=(NOW-timedelta(seconds=2)).isoformat(),age_seconds=2)
        for enabled, returned_new in ((False,False),(True,False),(True,True)):
            calls=[]
            class Client:
                def __init__(self,_):pass
                def __enter__(self):return self
                def __exit__(self,*_):pass
                def request(self,kind,**fields):
                    calls.append(kind)
                    return {"config/device_registry/list":devices,"config/entity_registry/list":entities,
                        "rootline_observer/snapshot":old,"rootline_observer/query":fresh if returned_new else old}[kind]
            source={**ENV,"ROOTLINE_HOME_ASSISTANT_OBSERVER_QUERY_ENABLED":str(enabled).lower(),
                "ROOTLINE_HOME_ASSISTANT_OBSERVER_BINDINGS":json.dumps({"100204e9bc":{
                    "generation":"test-generation","qualification_id":"test-qualification"}})}
            result=ha.read_registered_device("100204e9bc",environ=source,now=NOW,
                not_before=(NOW-timedelta(seconds=1)).isoformat(),client_factory=Client)
            with self.subTest(enabled=enabled,returned_new=returned_new):
                self.assertEqual(calls.count("rootline_observer/query"),int(enabled))
                self.assertEqual(result["current_outputs_authoritative"],enabled and returned_new)
                if not returned_new:
                    self.assertEqual(result["channels"][0]["observed_at"],(NOW-timedelta(seconds=2)).isoformat())
                    self.assertEqual(result["channels"][0]["output_state"],"Unknown")

    def test_transport_carries_attempt_clock_only_to_exact_output_read(self):
        transport=RootlineIFTTTTransport(token_store=None,environ=ENV)
        with patch.object(ha,"send_state",return_value={"provider_command_attempted":True,
                "accepted_unambiguous":False,"status":"provider_outcome_ambiguous","command_attempted_at":NOW.isoformat()}):
            result=transport.set_state(device_id="100204e9bc",channel=1,state="OFF",idempotency_key="OWNED:OFF:1")
        self.assertTrue(result["provider_command_attempted"])
        snap=ha.normalize_snapshot("100204e9bc",*fixture(),now=NOW)
        with patch.object(ha,"read_registered_device",return_value=snap) as read:
            transport.read_output_state(device_id="100204e9bc",channel=1)
            self.assertEqual(read.call_args.kwargs["not_before"],NOW.isoformat())
            transport.read_output_state(device_id="100204e9bc",channel=2)
            self.assertNotIn("not_before",read.call_args.kwargs)

    def test_missing_attempt_clock_refuses_cached_read(self):
        transport=RootlineIFTTTTransport(token_store=None,environ=ENV)
        with patch.object(ha,"send_state",return_value={"provider_command_attempted":True,"status":"accepted"}):
            transport.set_state(device_id="100204e9bc",channel=1,state="OFF",idempotency_key="OWNED:OFF:1")
        with patch.object(ha,"read_registered_device") as read:
            with self.assertRaises(RuntimeError):transport.read_output_state(device_id="100204e9bc",channel=1)
            read.assert_not_called()


class CanonicalTimerTests(unittest.TestCase):
    def test_current_configuration_retains_original_clocks_and_fails_closed(self):
        from copy import deepcopy
        from unittest.mock import MagicMock
        payload = {"http_status": 200, "params": {"device_id": "1002851416"},
            "body": {"device_id": "1002851416", "firmware": "1.2.0", "channels": [
                {"channel": 1, "native_auto_off_enabled": False, "native_auto_off_seconds": 36000}]}}
        observed = (NOW-timedelta(days=5)).isoformat()
        snapshot = {"device_id": "1002851416", "device_model": "MINIR4", "device_uiid": 138,
            "firmware": "1.2.0", "retrieved_at": (NOW-timedelta(hours=2)).isoformat(),
            "current_outputs_authoritative": False, "observation_fresh": False,
            "channels": [{"channel": 1, "output_state": "Unknown", "observation_fresh": False,
                "observed_at": (NOW-timedelta(hours=2)).isoformat(), "native_auto_off_enabled": "Unknown"}]}
        faults = (None, "invalidated", "payload_hash", "reference_hash", "wrong_device", "wrong_channel",
            "timer_enabled", "timer_missing", "wrong_firmware", "future", "resolver_invalid", "no_record",
            "wrong_profile", "not_active", "wrong_source", "seconds_bool", "params_wrong", "http_failed")
        for fault in faults:
            with self.subTest(fault=fault):
                material = deepcopy(payload)
                if fault == "wrong_device": material["body"]["device_id"]="other"
                if fault == "wrong_channel": material["body"]["channels"][0]["channel"]=2
                if fault == "timer_enabled": material["body"]["channels"][0]["native_auto_off_enabled"]=True
                if fault == "timer_missing": del material["body"]["channels"][0]["native_auto_off_enabled"]
                if fault == "wrong_firmware": material["body"]["firmware"]="2.0.0"
                if fault == "seconds_bool": material["body"]["channels"][0]["native_auto_off_seconds"]=True
                if fault == "params_wrong": material["params"]["device_id"]="other"
                if fault == "http_failed": material["http_status"]=503
                digest = ha._digest(material)
                reference = {"source":"provider", "evidence_id":"provider-config", "sha256":digest,
                    "observed_at": observed}
                if fault == "future": reference["observed_at"]=(NOW+timedelta(seconds=1)).isoformat()
                if fault == "wrong_source": reference["source"]="canonical"
                loaded = {"registry_generation":6, "device_record":{"standing_authority":True,
                    "commissioning_stage":"standing_active", "commissioning_evidence":{"provider_readback":reference}}}
                if fault == "not_active": loaded["device_record"]["standing_authority"]=False
                if fault == "payload_hash": material["extra"]="unsealed"
                connect = MagicMock()
                connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchone.return_value = (
                    material, "f"*64 if fault == "reference_hash" else digest, fault != "invalidated")
                resolved = {"evidence_id":"provider-config", "sha256":digest, "current":fault != "resolver_invalid"}
                with patch("modules.telemetry.rootline_device_spine.load_device_record", return_value=None if fault == "no_record" else loaded) as loader, patch(
                        "modules.telemetry.rootline_device_spine.CanonicalAuthorityResolver.evidence", return_value=resolved), patch(
                        "modules.telemetry.rootline_borehole_conditions.continuous_device_profile", return_value=fault not in {"wrong_profile","no_record"}):
                    result = ha.canonical_borehole_timer(snapshot, connect_factory=connect, now=NOW)
                loader.assert_called_once_with("ewelink:ewelink_owner_account:1002851416:1", connect_factory=connect)
                if fault:
                    self.assertEqual(result, snapshot)
                else:
                    self.assertIs(result["channels"][0]["native_auto_off_enabled"], False)
                    self.assertEqual(result["channels"][0]["native_auto_off_observed_at"], observed)
                    self.assertEqual(result["channels"][0]["native_auto_off_registry_generation"], 6)
                    self.assertEqual(result["retrieved_at"], snapshot["retrieved_at"])
                    self.assertIs(result["current_outputs_authoritative"], False)
                    self.assertIs(result["observation_fresh"], False)
                    self.assertEqual(result["channels"][0]["output_state"], "Unknown")
                    self.assertEqual(snapshot["channels"][0]["native_auto_off_enabled"], "Unknown")


def test_precommand_diagnostic_is_bounded_and_does_not_expose_exception():
    class Client:
        def __init__(self,_): raise RuntimeError("secret credential and device details")
    value=ha.send_state(environ=ENV,device_id="100204e9bc",channel=1,state="OFF",client_factory=Client)
    assert value["status"]=="home_assistant_command_not_sent"
    assert value["provider_command_attempted"] is False
    assert value["diagnostic"]["phase"]=="connection"
    assert value["diagnostic"]["reason"]=="unclassified"
    assert "secret" not in repr(value) and "credential" not in repr(value)
    assert 0<=value["diagnostic"]["elapsed_ms"]<=120000
    assert "command_attempted_at" not in value


class CloudMiniR4RegistryTests(unittest.TestCase):
    """Provider-shaped public metadata, with no private account or MAC fields."""
    ENTRY = "synthetic-sonoff-entry"

    def cloud_fixture(self, device_id="1002851416"):
        devices, entities, _ = fixture(device_id)
        devices[0].update(identifiers=[["sonoff", device_id]], config_entries=[self.ENTRY])
        for channel, entity in enumerate(entities, 1):
            entity.update(platform="sonoff", unique_id=f"{device_id}_{channel}",
                config_entry_id=self.ENTRY)
        envelope = HomeAssistantTests().observer_envelope()
        envelope.update(device_id=device_id, model=ha.MODELS[device_id],
            uiid=138 if device_id == "1002851416" else 4,
            source_authentication="authenticated_ewelink_cloud", transport="sonoff_cloud",
            sonoff_entry_id=self.ENTRY)
        if device_id == "1002851416":
            envelope["channels"] = envelope["channels"][:1]
            # SonoffLAN uses domain as part of identity; its selector legitimately
            # shares the MINI switch's unique ID and device pointer.
            entities.append({**entities[0], "entity_id": "select.synthetic_startup_1"})
        for row in envelope["channels"]:
            row.update(source="sonoff_cloud_query", sequence_kind="correlated_provider_query")
        source = {**ENV, "ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT": "sonoff_cloud",
            "ROOTLINE_HOME_ASSISTANT_COMMAND_PATH": "native",
            "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID": self.ENTRY}
        return devices, entities, envelope, source

    def read(self, devices, entities, envelope, source):
        calls = []
        class Client:
            def __init__(self, _): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def request(self, kind, **fields):
                calls.append(kind)
                return {"config/device_registry/list": devices,
                    "config/entity_registry/list": entities,
                    "rootline_observer/snapshot": envelope}[kind]
        value = ha.read_registered_device(envelope["device_id"], environ=source,
            now=NOW, client_factory=Client)
        self.assertEqual(calls, ["config/device_registry/list",
            "config/entity_registry/list", "rootline_observer/snapshot"])
        return value

    def test_cloud_minir4_switch_and_select_share_uid_without_adding_control_channels(self):
        devices, entities, envelope, source = self.cloud_fixture()
        self.assertEqual(entities[0]["unique_id"], entities[1]["unique_id"])
        self.assertEqual(entities[0]["device_id"], entities[1]["device_id"])
        entities[0]["entity_id"] = "switch.synthetic_renamed_borehole_1"
        value = self.read(devices, entities, envelope, source)
        self.assertTrue(value["current_outputs_authoritative"])
        self.assertEqual([(r["channel"], r["entity_id"]) for r in value["channels"]],
            [(1, "switch.synthetic_renamed_borehole_1")])
        self.assertEqual(value["retrieved_at"], NOW.isoformat())
        self.assertEqual(value["provider_control_calls"], 0)
        self.assertFalse(value["actuation_configuration_safe"])

    def test_cloud_minir4_wrong_switch_identity_stays_refused_through_consumer(self):
        from copy import deepcopy
        faults = ("unsuffixed_uid", "wrong_channel_uid", "duplicate_switch",
            "duplicate_wrong_pointer", "wrong_pointer", "missing_pointer", "wrong_entry",
            "wrong_selected_entry", "missing_selected_entry", "disabled_entity",
            "disabled_device", "wrong_model", "wrong_manufacturer", "wrong_platform",
            "wrong_device_platform", "duplicate_device", "malformed_entity_id",
            "non_switch_domain", "missing_uid", "boolean_uid", "selector_only",
            "malformed_companion_id", "companion_wrong_pointer", "companion_disabled",
            "duplicate_selector", "unknown_companion_domain", "missing_companion_id",
            "malformed_switch_shadow", "unknown_uid_shadow")
        for fault in faults:
            devices, entities, envelope, source = self.cloud_fixture()
            switch = entities[0]
            if fault == "unsuffixed_uid": switch["unique_id"] = "1002851416"
            if fault == "wrong_channel_uid": switch["unique_id"] = "1002851416_2"
            if fault in {"duplicate_switch", "duplicate_wrong_pointer"}:
                duplicate = {**switch, "entity_id": "switch.synthetic_duplicate_1"}
                if fault == "duplicate_wrong_pointer": duplicate["device_id"] = "wrong-device"
                entities.append(duplicate)
            if fault == "wrong_pointer": switch["device_id"] = "wrong-device"
            if fault == "missing_pointer": del switch["device_id"]
            if fault == "wrong_entry": switch["config_entry_id"] = "other-sonoff-entry"
            if fault == "wrong_selected_entry": source["ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID"] = "other-sonoff-entry"
            if fault == "missing_selected_entry": del source["ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID"]
            if fault == "disabled_entity": switch["disabled_by"] = "user"
            if fault == "disabled_device": devices[0]["disabled_by"] = "user"
            if fault == "wrong_model": devices[0]["model"] = "4CHPROR3"
            if fault == "wrong_manufacturer": devices[0]["manufacturer"] = "other"
            if fault == "wrong_platform": switch["platform"] = "mqtt"
            if fault == "wrong_device_platform": devices[0]["identifiers"] = [["mqtt", "1002851416"]]
            if fault == "duplicate_device": devices.append({**deepcopy(devices[0]), "id": "duplicate-device"})
            if fault == "malformed_entity_id": switch["entity_id"] = "switch.invalid-name"
            if fault == "non_switch_domain": switch["entity_id"] = "sensor.synthetic_power"
            if fault == "missing_uid": del switch["unique_id"]
            if fault == "boolean_uid": switch["unique_id"] = True
            if fault == "selector_only": entities.pop(0)
            if fault == "malformed_companion_id": entities[1]["entity_id"] = "select.invalid-name"
            if fault == "companion_wrong_pointer": entities[1]["device_id"] = "wrong-device"
            if fault == "companion_disabled": entities[1]["disabled_by"] = "user"
            if fault == "duplicate_selector": entities.append(deepcopy(entities[1]))
            if fault == "unknown_companion_domain": entities[1]["entity_id"] = "sensor.synthetic_unknown"
            if fault == "missing_companion_id": del entities[1]["entity_id"]
            if fault == "malformed_switch_shadow":
                entities.append({**switch, "entity_id": "switch.invalid-name"})
            if fault == "unknown_uid_shadow": entities.append({**switch, "entity_id": None})
            with self.subTest(fault=fault), self.assertRaises(ha.HomeAssistantUnavailable):
                self.read(devices, entities, envelope, source)

    def test_legacy_mqtt_and_cloud_four_channel_binding_behavior_is_preserved(self):
        for device_id in ha.MODELS:
            devices, entities, _ = fixture(device_id)
            with self.subTest(route="mqtt", device_id=device_id):
                self.assertEqual(len(ha.bind_entities(device_id, devices, entities)[1]),
                    1 if device_id == "1002851416" else 4)
        for device_id in ("100204e9bc", "100204d497"):
            devices, entities, envelope, source = self.cloud_fixture(device_id)
            with self.subTest(route="cloud", device_id=device_id):
                self.assertEqual(len(self.read(devices, entities, envelope, source)["channels"]), 4)
                entities.append({**entities[0], "entity_id": "select.synthetic_same_uid"})
                with self.assertRaises(ha.HomeAssistantUnavailable):
                    self.read(devices, entities, envelope, source)


# Owned cloud OFF uses the existing canonical shutdown slot, never a cached route
# alone. These synthetic provider replies prove commands, not physical output.
def _owned_cloud_proof(execution, state, *, at, attempt=1):
    from modules.telemetry.rootline_command_acceptance import RECEIPT, digest
    key = execution["execution_id"]+(":ON" if state == "ON" else f":OFF:{attempt}")
    issued = at.isoformat()
    proof = {"version":"rootline_controller_command.v1", "accepted":True,
        "status":"controller_accepted", "availability":"online", "transport":"sonoff_cloud",
        "device_id":execution["device_id"], "channel":execution["channel"], "state":state,
        "attempt_id":key, "issued_at":issued, "expires_at":(at+timedelta(seconds=30)).isoformat(),
        "responded_at":issued, "response_digest":"a"*64,
        "provider_confirmation":{"version":"rootline_sonoff_cloud_confirmation.v1",
            "source":"authenticated_provider_query", "device_id":execution["device_id"],
            "channel":execution["channel"], "state":state, "sonoff_entry_id":"entry-12345678",
            "received_at":issued, "command_acknowledged_at":issued,
            "command_sequence":"100", "query_sequence":"101", "command_error":0,
            "query_error":0, "command_response_digest":"b"*64, "observer_epoch":"c"*32}}
    receipt = {"contract_version":RECEIPT, "accepted_unambiguous":True,
        "provider_command_attempted":True, "provider":"home_assistant", "status":"accepted",
        "device_id":execution["device_id"], "channel":execution["channel"],
        "entity_id":"switch.audit_injection_1", "requested_state":state,
        "idempotency_key":key, "command_attempted_at":issued, "accepted_at":issued,
        "controller_acceptance":proof}
    receipt["receipt_sha256"] = digest(receipt)
    return receipt


def _owned_cloud_execution():
    from modules.telemetry.rootline_command_acceptance import MODE
    value = {"execution_id":"owned-cloud-off-synthetic", "acceptance_mode":MODE,
        "device_id":"100204d497", "channel":1, "auxiliary_device_id":"FERTILIZER-INJECTION-CH1",
        "claimed_at":(NOW-timedelta(seconds=5)).isoformat(),
        "primary_stop_deadline":(NOW+timedelta(seconds=300)).isoformat(),
        "stop_mode":"scheduled", "state":"Active", "job_id":"synthetic-job", "job_sha256":"d"*64}
    value["command_on_receipt"] = _owned_cloud_proof(value,"ON",at=NOW)
    return value


def _fake_owned_off_database(monkeypatch, value, rows=None):
    """Only database I/O is fake; dispatch_owned_off and its ownership checks run."""
    from contextlib import contextmanager
    from copy import deepcopy
    from types import ModuleType
    import sys
    from modules import telemetry
    from modules.telemetry import rootline_controller_shutdown as shutdown
    events = deepcopy(rows if rows is not None else [
        {**value,"action":"claim_auxiliary_before_on"},
        {"execution_id":value["execution_id"],"action":"record_auxiliary_on_outcome",
            "on_outcome":value.get("command_on_receipt")}])
    store = ModuleType("modules.telemetry.rootline_irrigation_execution_store")
    store.EVENT_SOURCE = "rootline_irrigation_execution"
    store._managed_edge_rows = lambda cursor,identity:deepcopy(events)
    def insert(cursor,action,body):
        events.append({**deepcopy(body),"action":action})
        return {"created":True}
    store._insert_managed_event = insert
    monkeypatch.setitem(sys.modules,store.__name__,store)
    monkeypatch.setattr(telemetry,"rootline_irrigation_execution_store",store,raising=False)
    class Cursor:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def execute(self,sql,params=None):self.sql=sql
        def fetchone(self):
            return (False,) if "select exists" in self.sql else (NOW,)
    class Connection:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def cursor(self):return Cursor()
    postgres = ModuleType("modules.oom_sakkie.bounded_postgres_read")
    postgres.connect_bounded_rootline_postgres = lambda **kwargs:Connection()
    monkeypatch.setitem(sys.modules,postgres.__name__,postgres)
    return shutdown,events


def test_owned_cloud_off_skips_registry_only_inside_actual_current_claim(monkeypatch):
    from copy import deepcopy
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    from modules.telemetry.rootline_command_acceptance import controller_accepted
    value = _owned_cloud_execution()
    shutdown,events = _fake_owned_off_database(monkeypatch,value)
    calls = []
    selected = {**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud",
        "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":"entry-12345678"}
    class Client:
        def __init__(self,env):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def request(self,kind,**request):
            calls.append((kind,deepcopy(request)))
            assert kind == "rootline_observer/command"
            proof = _owned_cloud_proof(value,"OFF",at=datetime.fromisoformat(request["issued_at"]))["controller_acceptance"]
            proof.update(request)
            return proof
    original = ha.send_state
    monkeypatch.setattr(ha,"send_state",lambda **kwargs:original(**kwargs,client_factory=Client))
    transport = RootlineIFTTTTransport(token_store=None,environ=selected)
    # Existing bounded read workers use copy_context; the slot is minted in
    # the actual sending thread, then forwarded explicitly to the HA adapter.
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    with execution_duty(value), ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(copy_context().run, lambda:shutdown.dispatch_owned_off({
            "execution":value,"dispatch":lambda attempt:transport.set_state(
                device_id=value["device_id"],channel=1,state="OFF",
                idempotency_key=value["execution_id"]+f":OFF:{attempt}")})).result()
    assert controller_accepted(result,value,"OFF")
    assert [kind for kind,_ in calls] == ["rootline_observer/command"]
    assert result["entity_id"] == value["command_on_receipt"]["entity_id"]
    assert result["entity_binding_receipt_sha256"] == value["command_on_receipt"]["receipt_sha256"]
    assert shutdown.current_owned_shutdown() is None
    assert [row["action"] for row in events][-2:] == ["claim_auxiliary_off_attempt","record_auxiliary_off_outcome"]
    with execution_duty(value):
        reused=shutdown.dispatch_owned_off({"execution":value,"dispatch":lambda attempt:
            (_ for _ in ()).throw(AssertionError("accepted OFF must not be resent"))})
    assert reused=={"reused_outcome":result}
    assert len(calls)==1 and shutdown.current_owned_shutdown() is None


def test_owned_cloud_off_missing_or_damaged_on_keeps_registry_recovery(monkeypatch):
    from copy import deepcopy
    from modules.telemetry.rootline_command_acceptance import digest
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    for damage in ("missing","old_queue_only","wrong_entry","damaged_digest","wrong_role","wrong_attempt","no_live_slot"):
        value = _owned_cloud_execution()
        if damage == "missing":value["command_on_receipt"] = None
        elif damage == "old_queue_only":
            value["command_on_receipt"].pop("controller_acceptance")
            value["command_on_receipt"]["receipt_sha256"] = digest({k:v for k,v in value["command_on_receipt"].items() if k!="receipt_sha256"})
        elif damage == "wrong_entry":
            value["command_on_receipt"]["controller_acceptance"]["provider_confirmation"]["sonoff_entry_id"] = "another-entry"
            value["command_on_receipt"]["receipt_sha256"] = digest({k:v for k,v in value["command_on_receipt"].items() if k!="receipt_sha256"})
        elif damage == "damaged_digest":value["command_on_receipt"]["receipt_sha256"]="0"*64
        shutdown,_ = _fake_owned_off_database(monkeypatch,value)
        calls=[]
        class Client:
            def __init__(self,env):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def request(self,kind,**kwargs):
                calls.append(kind)
                assert kind == "config/device_registry/list", damage
                raise TimeoutError("synthetic registry timeout")
        env={**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud",
            "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":"entry-12345678"}
        duty=deepcopy(value)
        if damage=="wrong_role":duty["auxiliary_device_id"]="FERTILIZER-MIXER-CH2"
        def send(attempt):
            return ha.send_state(environ=env,device_id=value["device_id"],channel=1,state="OFF",
                idempotency_key=value["execution_id"]+f":OFF:{attempt+(damage=='wrong_attempt')}",
                owned_shutdown=shutdown.current_owned_shutdown(),client_factory=Client)
        with execution_duty(duty):
            result=(send(1) if damage=="no_live_slot" else shutdown.dispatch_owned_off({"execution":value,"dispatch":send}))
        assert calls == ["config/device_registry/list"],damage
        assert result["provider_command_attempted"] is False
        assert result["status"] == "home_assistant_command_not_sent"
        assert shutdown.current_owned_shutdown() is None


def test_owned_cloud_off_final_role_recheck_blocks_after_callback_change(monkeypatch):
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    from modules.telemetry import rootline_device_registry as registry
    value=_owned_cloud_execution();shutdown,_=_fake_owned_off_database(monkeypatch,value)
    calls=[];original=registry.find_device_contract
    class Client:
        def __init__(self,env):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def request(self,*args,**kwargs):calls.append(args);raise AssertionError("must not send")
    def mutate():
        monkeypatch.setattr(registry,"find_device_contract",lambda *args:{**original(*args),"identity":"changed-role"})
    env={**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud",
        "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":"entry-12345678"}
    with execution_duty(value):
        result=shutdown.dispatch_owned_off({"execution":value,"dispatch":lambda attempt:
            ha.send_state(environ=env,device_id=value["device_id"],channel=1,state="OFF",
                idempotency_key=value["execution_id"]+f":OFF:{attempt}",
                owned_shutdown=shutdown.current_owned_shutdown(),before_send=mutate,client_factory=Client)})
    assert calls == []
    assert result["provider_command_attempted"] is False
    assert result["diagnostic"]["reason"] == "home_assistant_command_conditions_changed"


def test_bounded_off_one_known_precommand_timeout_retry_and_unchanged_other_results():
    from copy import deepcopy
    from modules.telemetry.rootline_controller_shutdown import bounded_off
    value=_owned_cloud_execution()
    known={"accepted_unambiguous":False,"provider_command_attempted":False,
        "provider":"home_assistant","status":"home_assistant_command_not_sent",
        "diagnostic":{"category":"timeout","phase":"entity_registry"}}
    cases=[(known,2),({**known,"diagnostic":{"category":"validation","phase":"entity_registry"}},1),
        ({**known,"provider_command_attempted":None},1),
        ({**known,"status":"shutdown_ownership_retired"},1),
        ({**known,"diagnostic":{"category":"timeout","phase":"before_send"}},1),
        ({**known,"provider_command_attempted":True,"status":"provider_outcome_ambiguous"},3)]
    for outcome,expected in cases:
        attempts=[]
        def store(action,body):
            assert action=="dispatch_controller_off"
            attempts.append(len(attempts)+1)
            return deepcopy(outcome)
        result=bounded_off(value,store,None)
        assert len(attempts)==expected,(outcome,attempts)
        assert result["commands"]==(expected if outcome.get("provider_command_attempted") is True else 0)


def test_owned_cloud_off_unknown_receipt_never_blocks_original_safety_route(monkeypatch):
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    value=_owned_cloud_execution();value["command_on_receipt"]=None
    shutdown,_=_fake_owned_off_database(monkeypatch,value)
    calls=[];env={**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud",
        "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":"entry-12345678"}
    devices=[{"id":"current-device","identifiers":[["sonoff",value["device_id"]]],
        "manufacturer":"SONOFF","model":"4CHPROR3","config_entries":["entry-12345678"]}]
    entities=[{"platform":"sonoff","unique_id":f"{value['device_id']}_{i}",
        "config_entry_id":"entry-12345678","device_id":"current-device",
        "entity_id":f"switch.current_{i}"} for i in range(1,5)]
    class Client:
        def __init__(self,env):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def request(self,kind,**request):
            calls.append(kind)
            if kind=="config/device_registry/list":return devices
            if kind=="config/entity_registry/list":return entities
            proof=_owned_cloud_proof(value,"OFF",at=datetime.fromisoformat(request["issued_at"]))["controller_acceptance"]
            proof.update(request);return proof
    original=ha.send_state
    monkeypatch.setattr(ha,"send_state",lambda **kwargs:original(**kwargs,client_factory=Client))
    transport=RootlineIFTTTTransport(token_store=None,environ=env)
    with execution_duty(value):
        result=shutdown.dispatch_owned_off({"execution":value,"dispatch":lambda attempt:
            transport.set_state(device_id=value["device_id"],channel=1,state="OFF",
                idempotency_key=value["execution_id"]+f":OFF:{attempt}")})
    assert result["accepted_unambiguous"] is True
    assert result["entity_id"]=="switch.current_1"
    assert "entity_binding_source" not in result
    assert calls==["config/device_registry/list","config/entity_registry/list","rootline_observer/command"]


def test_owned_cloud_off_slot_does_not_escape_and_callbacks_keep_order(monkeypatch):
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    value=_owned_cloud_execution();shutdown,_=_fake_owned_off_database(monkeypatch,value)
    from contextvars import copy_context
    captured=[];contexts=[];calls=[];env={**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud",
        "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":"entry-12345678"}
    class Client:
        def __init__(self,env):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def request(self,kind,**request):
            calls.append(kind)
            if kind!="rootline_observer/command":raise TimeoutError("synthetic registry timeout")
            proof=_owned_cloud_proof(value,"OFF",at=datetime.fromisoformat(request["issued_at"]))["controller_acceptance"]
            proof.update(request);return proof
    def send(attempt):
        captured.append(shutdown.current_owned_shutdown())
        contexts.append(copy_context())
        return ha.send_state(environ=env,device_id=value["device_id"],channel=1,state="OFF",
            idempotency_key=value["execution_id"]+f":OFF:{attempt}",owned_shutdown=captured[-1],
            before_send=lambda:calls.append("before"),network_attempt=lambda:calls.append("attempt"),client_factory=Client)
    with execution_duty(value):
        result=shutdown.dispatch_owned_off({"execution":value,"dispatch":send})
        assert result["accepted_unambiguous"] is True
        assert calls==["before","attempt","rootline_observer/command"]
        calls.clear()
        assert contexts[0].run(shutdown.current_owned_shutdown) is None
        replay=contexts[0].run(lambda:ha.send_state(environ=env,device_id=value["device_id"],channel=1,state="OFF",
            idempotency_key=value["execution_id"]+":OFF:1",owned_shutdown=captured[0],client_factory=Client))
    assert calls==["config/device_registry/list"]
    assert replay["provider_command_attempted"] is False
    assert shutdown.current_owned_shutdown() is None


def test_owned_cloud_off_live_slot_resets_when_dispatch_raises(monkeypatch):
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    value=_owned_cloud_execution();shutdown,events=_fake_owned_off_database(monkeypatch,value)
    captured=[]
    def fail(attempt):
        captured.append(shutdown.current_owned_shutdown())
        assert captured[-1] is not None
        raise RuntimeError("synthetic dispatch failure")
    with execution_duty(value):
        result=shutdown.dispatch_owned_off({"execution":value,"dispatch":fail})
    assert result["status"]=="shutdown_response_unknown"
    assert result["provider_command_attempted"] is True
    assert shutdown.current_owned_shutdown() is None
    assert events[-1]["action"]=="record_auxiliary_off_outcome"


def test_owned_cloud_off_actual_transport_rejects_foreign_duty_before_connection(monkeypatch):
    from modules.telemetry.rootline_ewelink_request_budget import execution_duty
    value=_owned_cloud_execution();shutdown,_=_fake_owned_off_database(monkeypatch,value)
    calls=[]
    monkeypatch.setattr(ha,"send_state",lambda **kwargs:calls.append(kwargs))
    transport=RootlineIFTTTTransport(token_store=None,environ={**ENV,
        "ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud",
        "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":"entry-12345678"})
    with execution_duty({**value,"auxiliary_device_id":"FERTILIZER-MIXER-CH2"}):
        result=shutdown.dispatch_owned_off({"execution":value,"dispatch":lambda attempt:
            transport.set_state(device_id=value["device_id"],channel=1,state="OFF",
                idempotency_key=value["execution_id"]+f":OFF:{attempt}")})
    assert calls==[]
    assert result["status"]=="scheduled_execution_binding_missing"
    assert result["provider_command_attempted"] is False
    assert shutdown.current_owned_shutdown() is None


# Offline recovery regression: genuine existing cloud-observer producer shape.
def cloud_borehole_route(*, now=None):
    from modules.telemetry.rootline_command_acceptance import digest, MODE, ROUTE
    now = now or datetime.now(timezone.utc)
    devices, entities, _ = fixture("1002851416")
    devices[0].update(identifiers=[["sonoff", "1002851416"]], config_entries=["synthetic_entry_123"])
    entities[0].update(platform="sonoff", unique_id="1002851416_1", config_entry_id="synthetic_entry_123")
    env = {**ENV, "ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT": "sonoff_cloud",
        "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID": "synthetic_entry_123"}
    envelope = {"contract_version": "rootline_sonoff_observation.v1", "device_id": "1002851416",
        "model": ha.MODELS["1002851416"], "uiid": 138, "control_commands": 0, "maximum_age_seconds": 60,
        "source_authentication": "authenticated_ewelink_cloud", "transport": "sonoff_cloud",
        "sonoff_entry_id": "synthetic_entry_123", "observer_epoch": "a"*32, "generated_at": now.isoformat(),
        "channels": [{"channel": 1, "state": "OFF", "fresh": True, "received_at": now.isoformat(),
            "age_seconds": 0, "source": "sonoff_cloud_query", "sequence_kind": "correlated_provider_query",
            "sequence": "123456789", "report_digest": "b"*64}]}
    observed = ha.observer_snapshot("1002851416", devices, entities, envelope, now=now, environ=env)
    route = {"contract_version": ROUTE, "acceptance_mode": MODE, "device_id": "1002851416",
        "device_model": ha.MODELS["1002851416"], "device_uiid": 138, "ha_device_id": "registry-device",
        "command_route_ready": True, "route_checked_at": now.isoformat(), "retrieved_at": now.isoformat(),
        "current_outputs_authoritative": False, "provider_control_calls": 0,
        "channels": [{"channel": 1, "entity_id": entities[0]["entity_id"], "output_state": "Unknown"}],
        "controller_observation": observed,
        "reported_output_state": observed["channels"][0]["output_state"],
        "reported_state_source": "authenticated_provider_query",
        "reported_state_changed_at": observed["channels"][0]["observed_at"],
        "reported_state_updated_at": observed["channels"][0]["observed_at"]}
    route["response_digest"] = digest(route)
    return route


class BoreholeCloudRecoveryEvidenceTests(unittest.TestCase):
    def test_actual_nested_producer_preserves_original_clock_and_configuration(self):
        from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
        value = cloud_borehole_route()
        proof = output_evidence_from_snapshot(value, device_id="1002851416", channel=1)
        self.assertTrue(proof["authoritative"])
        self.assertEqual(proof["state"], "OFF")
        self.assertEqual(proof["retrieved_at"], value["controller_observation"]["retrieved_at"])
        self.assertEqual(proof["evidence_id"], value["controller_observation"]["response_digest"])
        self.assertIs(proof["command_route"]["current_outputs_authoritative"], False)
        self.assertEqual(proof["borehole_configuration"]["output_state"], "Unknown")

    def test_nested_off_negative_identity_provenance_and_original_clocks(self):
        from copy import deepcopy
        from modules.telemetry.rootline_command_acceptance import digest
        from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
        cases = ["missing", "lan", "unqualified", "not_authoritative", "on", "unknown", "wrong_device", "wrong_entity",
            "wrong_channel", "bool_channel", "duplicate_channel", "stale", "future", "clock_mismatch", "api_clock",
            "digest", "outer_digest", "wrong_source", "wrong_model", "wrong_uiid", "control_calls", "wrong_clock_source", "outer_on", "outer_unknown", "outer_source", "outer_changed", "outer_updated"]
        for fault in cases:
            with self.subTest(fault=fault):
                value = cloud_borehole_route(); nested = value["controller_observation"]; row=nested["channels"][0]
                if fault == "missing": value.pop("controller_observation")
                if fault == "lan": nested["observer_source_authentication"]="unauthenticated_sonoff_lan_protocol"
                if fault == "unqualified": nested["observer_qualified"]=False
                if fault == "not_authoritative": nested["current_outputs_authoritative"]=False
                if fault in {"on","unknown"}: row["output_state"]=fault.upper()
                if fault == "wrong_device": nested["device_id"]="100204e9bc"
                if fault == "wrong_entity": row["entity_id"]="switch.other"
                if fault == "wrong_channel": row["channel"]=2
                if fault == "bool_channel": row["channel"]=True
                if fault == "duplicate_channel": nested["channels"].append(deepcopy(row))
                if fault == "stale": nested["retrieved_at"]=row["observed_at"]=(datetime.now(timezone.utc)-timedelta(seconds=61)).isoformat()
                if fault == "future": nested["retrieved_at"]=row["observed_at"]=(datetime.now(timezone.utc)+timedelta(seconds=1)).isoformat()
                if fault == "clock_mismatch": row["observed_at"]=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
                if fault == "api_clock": nested["api_received_at"]=(datetime.now(timezone.utc)+timedelta(seconds=1)).isoformat()
                if fault == "wrong_source": row["observation_source"]="query"
                if fault == "wrong_model": nested["device_model"]="other"
                if fault == "wrong_uiid": nested["device_uiid"]=4
                if fault == "control_calls": nested["provider_control_calls"]=1
                if fault == "wrong_clock_source": nested["freshness_clock_source"]="api_read"
                if fault == "outer_on": value["reported_output_state"]="ON"
                if fault == "outer_unknown": value["reported_output_state"]="Unknown"
                if fault == "outer_source": value["reported_state_source"]="home_assistant_entity_report_not_independently_verified"
                if fault == "outer_changed": value["reported_state_changed_at"]=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
                if fault == "outer_updated": value["reported_state_updated_at"]=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
                nested["response_digest"]=digest({k:v for k,v in nested.items() if k!="response_digest"})
                if fault == "digest": nested["response_digest"]="0"*64
                value["response_digest"]=digest({k:v for k,v in value.items() if k!="response_digest"})
                if fault == "outer_digest": value["response_digest"]="0"*64
                proof=output_evidence_from_snapshot(value,device_id="1002851416",channel=1)
                self.assertFalse(proof["authoritative"])
                self.assertEqual(proof["state"],"Unknown")



class BoreholeFinalEdgeFreshOffTests(unittest.TestCase):
    def test_actual_transport_final_callback_uses_original_off_clock_and_never_replays_consumed_claim(self):
        from copy import deepcopy
        from modules.telemetry import rootline_ifttt_transport as adapter
        from modules.telemetry import rootline_irrigation_execution_store as persisted
        from modules.telemetry import rootline_owner_controls as owners
        from modules.telemetry.rootline_device_registry import get_device_contract
        from modules.telemetry.rootline_ewelink_request_budget import execution_duty
        from modules.telemetry import rootline_command_acceptance as ca
        from tests.test_rootline_command_mode import ENV as COMMAND_ENV
        from tests.test_rootline_controller_shutdown_postgres import OfflineBoreholeLedger, offline_borehole_claim
        from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
        for fault in ("valid","expires_at_callback","unknown","on","wrong_execution"):
            with self.subTest(fault=fault):
                initial=datetime.now(timezone.utc);current=[initial];assessed=initial-timedelta(seconds=29)
                energy={"eligible":True,"observed_at":assessed.isoformat(),"battery_soc_pct":90,"solar_power_w":3000,"grid_power_w":0,"load_power_w":1000,"battery_power_w":-1000,"battery_state":"charging"}
                conditions={"start_eligible":True,"stop_required":False,"protection_safe":True,"assessed_at":assessed.isoformat(),"event_id":"ROOTLINE-EXEC-"+"C"*32}
                duty=offline_borehole_claim(now=assessed,energy=energy,conditions=conditions)
                proof=output_evidence_from_snapshot(cloud_borehole_route(now=assessed),device_id="1002851416",channel=1)
                duty.update(claimed_at=(initial-timedelta(seconds=1)).isoformat(),provider_capacity_permit="home_assistant:"+"a"*64,
                    claim_provider_evidence={**proof,"execution_id":duty["execution_id"]})
                if fault=="unknown":duty["claim_provider_evidence"].update(authoritative=False,state="Unknown")
                if fault=="on":duty["claim_provider_evidence"]["state"]="ON"
                if fault=="wrong_execution":duty["claim_provider_evidence"]["execution_id"]="other"
                ledger=OfflineBoreholeLedger([duty]);commands=[];authorized=[];callbacks=[]
                class FixedClock(datetime):
                    @classmethod
                    def now(cls,tz=None):return current[0] if tz else current[0].replace(tzinfo=None)
                devices,entities,_=fixture("1002851416")
                devices[0].update(identifiers=[["sonoff","1002851416"]],config_entries=["synthetic_entry_123"])
                entities[0].update(platform="sonoff",unique_id="1002851416_1",config_entry_id="synthetic_entry_123")
                class Client:
                    deadline=10**20
                    def __init__(self,env):pass
                    def __enter__(self):return self
                    def __exit__(self,*args):pass
                    def request(self,kind,**request):
                        if kind=="config/device_registry/list":return devices
                        if kind=="config/entity_registry/list":return entities
                        assert kind=="rootline_observer/command"
                        commands.append(request)
                        response=_owned_cloud_proof(duty,"ON",at=current[0])["controller_acceptance"]
                        response.update(request);return response
                env={**ENV,**COMMAND_ENV,"ROOTLINE_BOREHOLE_ENABLED":"true","ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud","ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":"synthetic_entry_123"}
                transport=RootlineIFTTTTransport(token_store=object(),environ=env)
                contract=get_device_contract("BOREHOLE-1-MINI-R4-CH1")
                original_send=ha.send_state
                def injected_send(**kwargs):return original_send(**kwargs,client_factory=Client)
                def final_callback():
                    callbacks.append("durable_attempt_callback")
                    if fault=="expires_at_callback":current[0]=initial+timedelta(seconds=2)
                def sender():return transport._send_bound_state(contract=contract,device_id="1002851416",channel=1,state="ON",idempotency_key=duty["execution_id"]+":ON",network_attempt=final_callback)
                with ca.scope(env),execution_duty(duty),ledger.installed(),patch.object(adapter,"datetime",FixedClock),patch.object(ha,"datetime",FixedClock),patch.object(ha,"send_state",injected_send),patch.object(persisted,"authorize_command_on_sender",lambda value:authorized.append(deepcopy(value))),patch.object(persisted,"_current_borehole_conditions_match",return_value=True),patch.object(owners,"owner_start_allowed",return_value=True):
                    result=persisted._dispatch_managed_on_edge({**duty,"dispatch":sender},borehole=True)
                    before=deepcopy(commands)
                    persisted._dispatch_managed_on_edge({**duty,"dispatch":sender},borehole=True)
                self.assertEqual(commands,before)
                self.assertEqual(sum(row.get("action")=="claim_borehole_dispatch" for row in ledger.rows),1)
                if fault=="valid":self.assertEqual(len(commands),1);self.assertTrue(result["provider_command_attempted"])
                else:self.assertEqual(commands,[]);self.assertFalse(result["provider_command_attempted"])
                if fault=="expires_at_callback":
                    self.assertEqual(callbacks,["durable_attempt_callback"])
                    self.assertLess((current[0]-datetime.fromisoformat(duty["claimed_at"])).total_seconds(),30)
                self.assertTrue(authorized)
