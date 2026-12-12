"""Cloud-only adapter qualification; all sockets/session frames are synthetic."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib
from pathlib import Path
import sys
import types

import pytest

package = types.ModuleType("rootline_sonoff_transport_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "deploy/home-assistant/custom_components/rootline_observer")]
sys.modules.setdefault(package.__name__, package)
s = importlib.import_module(package.__name__ + ".sonoff")
c = importlib.import_module(package.__name__ + ".command")


class Store:
    value = None
    async def async_save(self, value):
        self.value = deepcopy(value)


class Cloud:
    def __init__(self):
        self.ws = types.SimpleNamespace(closed=False)
        self.online = True
        self.region = "eu"
        self.auth = {"at": "SYNTHETIC-TOKEN", "user": {"apikey": "SYNTHETIC-ACCOUNT"}}
        self.last_ts = 0
        self.number = 0
        self.sent = []
        self.handlers = []
        self.frames = []
        self.transform = lambda frame, query: frame
        self.after_ack = None
        self.mutate = False
    async def sequence(self):
        self.number += 1
        return str(1795850000000 + self.number)
    def dispatcher_connect(self, signal, handler):
        assert signal == "connected"
        self.handlers.append(handler)
        return lambda: self.handlers.remove(handler)
    async def _process_ws_msg(self, frame):
        self.frames.append(deepcopy(frame))
        if self.mutate and "params" in frame:
            frame["params"]["switches"][0]["switch"] = "on"
    async def send(self, device, params=None, sequence=None, timeout=5):
        assert timeout == 0  # No upstream response registration race.
        self.sent.append((device["deviceid"], deepcopy(params), sequence))
        frame = {"deviceid": device["deviceid"], "sequence": sequence, "error": 0}
        if params is None:
            frame["params"] = {"switches": [{"outlet": 0, "switch": "off"}, {"outlet": 1, "switch": "on"}]}
        frame = self.transform(frame, params is None)
        await self._process_ws_msg(frame)  # Response arrives before send returns.
        if params is not None and self.after_ack:
            self.after_ack()


def fixture():
    now = [datetime(2026, 11, 28, 8, tzinfo=timezone.utc)]
    receiver = types.SimpleNamespace(closed=False, availability={}, state=types.SimpleNamespace(
        utcnow=lambda: now[0], monotonic=lambda: now[0].timestamp(), config={"sonoff_entry_id": "entry-12345678", "devices": {
            identity: {"device_key": "SYNTHETIC-KEY-0123456789"} for identity in c.CHANNELS}}))
    cloud = Cloud()
    registry = types.SimpleNamespace(cloud=cloud, devices={identity: {"deviceid": identity,
        "extra": {"uiid": s.DEVICES[identity][1]}, "productModel": s.DEVICES[identity][0], "brandName": "SONOFF", "online": True, "apikey": "SYNTHETIC-ACCOUNT"} for identity in c.CHANNELS})
    entry = types.SimpleNamespace(entry_id="entry-12345678", domain="sonoff", options={"mode": "cloud"},
        state=types.SimpleNamespace(value="loaded"))
    hass = types.SimpleNamespace(data={"sonoff": {"entry-12345678": registry}},
        config_entries=types.SimpleNamespace(async_get_entry=lambda identity: entry))
    transport = s.SonoffTransport(hass, receiver, version_reader=lambda: "3.13.3")
    request = {"device_id": "100204d497", "channel": 1, "state": "OFF", "attempt_id": "execution:OFF:1",
        "issued_at": now[0].isoformat(), "expires_at": (now[0]+timedelta(seconds=30)).isoformat()}
    return now, receiver, cloud, registry, hass, transport, request


def test_early_raw_replies_confirm_and_durable_restart_never_replays():
    async def run():
        _, receiver, cloud, _, _, transport, request = fixture()
        store = Store()
        result = await c.CommandAdapter(receiver, store, transport=transport).command(request, None)
        assert result["accepted"] is True and result["transport"] == "sonoff_cloud"
        assert len(cloud.sent) == 2 and cloud.sent[0][1] == {"switches": [{"outlet": 0, "switch": "off"}]}
        assert cloud.sent[1][1] is None and cloud.sent[0][2] != cloud.sent[1][2]
        proof = result["provider_confirmation"]
        assert proof["query_sequence"] == cloud.sent[1][2]
        again = await c.CommandAdapter(receiver, store, store.value, transport=transport).command(request, None)
        assert again == result and len(cloud.sent) == 2
        assert transport.snapshot(request["device_id"])["channels"][0]["state"] == "OFF"
        transport.close()
    asyncio.run(run())


@pytest.mark.parametrize("change", [
    lambda f: {**f, "deviceid": "100204e9bc"},
    lambda f: {**f, "sequence": "old"},
    lambda f: {**f, "error": False},
    lambda f: {**f, "error": "0"},
    lambda f: {**f, "error": 1},
    lambda f: {**f, "action": "update"},
    lambda f: {**f, "config": f["params"]},
    lambda f: {k: v for k, v in f.items() if k != "params"},
    lambda f: {**f, "params": {"switches": [{"outlet": 1, "switch": "off"}]}},
    lambda f: {**f, "params": {"switches": [{"outlet": 0, "switch": "off"}, {"outlet": 0, "switch": "off"}]}},
])
def test_wrong_or_unproven_query_never_confirms_and_consumed_attempt_cannot_replay(change):
    async def run():
        _, receiver, cloud, _, _, transport, request = fixture()
        cloud.transform = lambda frame, query: change(frame) if query else frame
        store = Store()
        adapter = c.CommandAdapter(receiver, store, transport=transport)
        task = asyncio.create_task(adapter.command(request, None))
        # Invalid frames are ignored; cancellation leaves the durable claim unknown.
        for _ in range(8):
            await asyncio.sleep(0)
        if not task.done():
            task.cancel()
        try:
            result = await task
            assert not result["accepted"]
        except asyncio.CancelledError:
            pass
        assert store.value["devices"][request["device_id"]]["attempts"][request["attempt_id"]]["result"]["accepted"] is False
        count = len(cloud.sent)
        replay = await c.CommandAdapter(receiver, store, store.value, transport=transport).command(request, None)
        assert not replay["accepted"] and len(cloud.sent) == count
        transport.close()
    asyncio.run(run())


def test_pending_login_is_not_sent_and_later_entry_load_is_resolved_without_restart():
    async def run():
        _, receiver, cloud, registry, hass, transport, request = fixture()
        hass.data["sonoff"].clear()
        store = Store()
        adapter = c.CommandAdapter(receiver, store, transport=transport)
        result = await adapter.command(request, None)
        assert result["status"] == "controller_not_sent" and cloud.sent == []
        hass.data["sonoff"]["entry-12345678"] = registry
        request = {**request, "attempt_id": "execution:OFF:2"}
        result = await adapter.command(request, None)
        assert result["accepted"] and len(cloud.sent) == 2
        transport.close()
    asyncio.run(run())


def test_reconnect_between_ack_and_query_keeps_owned_uncertainty_and_restores_hook():
    async def run():
        _, receiver, cloud, _, _, transport, request = fixture()
        original = cloud._process_ws_msg
        def disconnect():
            cloud.online = False
            for handler in tuple(cloud.handlers):
                handler()
        cloud.after_ack = disconnect
        result = await c.CommandAdapter(receiver, Store(), transport=transport).command(request, None)
        assert not result["accepted"] and result["controller_command_attempted"] is True
        assert len(cloud.sent) == 1 and cloud._process_ws_msg == original
        assert transport.snapshot(request["device_id"])["channels"][0]["state"] == "Unknown"
    asyncio.run(run())


def test_vendor_mutation_cannot_rewrite_captured_query_and_detach_preserves_another_hook():
    async def run():
        _, receiver, cloud, _, _, transport, request = fixture()
        cloud.mutate = True
        result = await c.CommandAdapter(receiver, Store(), transport=transport).command(request, None)
        assert result["accepted"] and transport.reports[request["device_id"]]["states"][1] == "OFF"
        async def other(frame): pass
        cloud._process_ws_msg = other
        transport.close()
        assert cloud._process_ws_msg is other
    asyncio.run(run())


def test_parallel_duplicate_is_serialized_and_other_account_is_untouched():
    async def run():
        _, receiver, cloud, _, hass, transport, request = fixture()
        other = Cloud()
        hass.data["sonoff"]["other-account"] = types.SimpleNamespace(cloud=other)
        adapter = c.CommandAdapter(receiver, Store(), transport=transport)
        first, second = await asyncio.gather(adapter.command(request, None), adapter.command(request, None))
        assert first == second and first["accepted"] and len(cloud.sent) == 2 and other.sent == []
        transport.close()
    asyncio.run(run())


def test_uncommissioned_right_channels_and_wrong_version_are_never_sent():
    async def run():
        _, receiver, cloud, _, _, transport, request = fixture()
        adapter = c.CommandAdapter(receiver, Store(), transport=transport)
        for channel in (3, 4):
            with pytest.raises(ValueError):
                await adapter.command({**request, "channel": channel}, None)
        transport.version_reader = lambda: "new-version"
        result = await adapter.command(request, None)
        assert result["status"] == "controller_not_sent" and cloud.sent == []
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["sequence", "command", "query"])
@pytest.mark.parametrize("change", ["account", "region", "socket", "entry", "registry", "offline", "closed"])
def test_every_exchange_revalidates_selected_identity_and_never_replays(stage, change):
    async def run():
        _, receiver, cloud, registry, hass, transport, request = fixture()
        def swap():
            if change == "account": cloud.auth["user"]["apikey"] = "SYNTHETIC-OTHER"
            elif change == "region": cloud.region = "us"
            elif change == "socket": cloud.ws = types.SimpleNamespace(closed=False)
            elif change == "entry":
                old = hass.config_entries.async_get_entry(transport.entry_id)
                hass.config_entries.async_get_entry = lambda key: deepcopy(old)
            elif change == "registry":
                hass.data["sonoff"][transport.entry_id] = types.SimpleNamespace(cloud=cloud, devices=registry.devices)
            elif change == "offline": registry.devices[request["device_id"]]["online"] = False
            else: receiver.closed = True
        if stage == "sequence":
            original = cloud.sequence
            async def sequence():
                value = await original(); swap(); return value
            cloud.sequence = sequence
        else:
            def transform(frame, query):
                if query == (stage == "query"): swap()
                return frame
            cloud.transform = transform
        store = Store()
        result = await c.CommandAdapter(receiver, store, transport=transport).command(request, None)
        assert result["accepted"] is False
        assert len(cloud.sent) == {"sequence": 0, "command": 1, "query": 2}[stage]
        receiver.closed = False
        count = len(cloud.sent)
        replay = await c.CommandAdapter(receiver, store, store.value, transport=transport).command(request, None)
        assert replay == result and len(cloud.sent) == count
        transport.close()
    asyncio.run(run())


def test_same_account_token_renewal_keeps_exact_session():
    async def run():
        _, receiver, cloud, _, _, transport, request = fixture()
        cloud.after_ack = lambda: cloud.auth.update(at="SYNTHETIC-RENEWED-TOKEN")
        result = await c.CommandAdapter(receiver, Store(), transport=transport).command(request, None)
        assert result["accepted"] is True
        transport.close()
    asyncio.run(run())


@pytest.mark.parametrize("value", [False, 0, 1, "true", None])
def test_explicit_offline_or_nonboolean_online_never_confirms(value):
    async def run():
        _, receiver, cloud, _, _, transport, request = fixture()
        cloud.transform = lambda frame, query: {**frame, "params": {**frame["params"], "online": value}} if query else frame
        store = Store(); task = asyncio.create_task(c.CommandAdapter(receiver, store, transport=transport).command(request, None))
        for _ in range(8): await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert store.value["devices"][request["device_id"]]["attempts"][request["attempt_id"]]["result"]["accepted"] is False
        transport.close()
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["store", "sequence"])
def test_expiry_after_durable_save_or_sequence_await_sends_no_on(stage):
    async def run():
        now, receiver, cloud, _, _, transport, request = fixture()
        request = {**request, "state": "ON", "attempt_id": "execution:ON"}
        store = Store()
        if stage == "store":
            original = store.async_save
            async def save(value):
                await original(value); now[0] += timedelta(seconds=31)
            store.async_save = save
        else:
            original = cloud.sequence
            async def sequence():
                value = await original(); now[0] += timedelta(seconds=31); return value
            cloud.sequence = sequence
        result = await c.CommandAdapter(receiver, store, transport=transport).command(request, None)
        assert not result["accepted"] and result["controller_command_attempted"] is False
        assert cloud.sent == []
        transport.close()
    asyncio.run(run())


def test_postsend_exception_and_close_cancel_are_consumed_without_future_leaks():
    async def run():
        _, receiver, cloud, _, _, transport, request = fixture()
        errors = []; loop = asyncio.get_running_loop(); previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: errors.append(context))
        try:
            entered = asyncio.Event(); blocked = asyncio.Event()
            async def send(*a, **k): entered.set(); await blocked.wait()
            cloud.send = send
            store = Store(); adapter = c.CommandAdapter(receiver, store, transport=transport)
            task = asyncio.create_task(adapter.command(request, None)); await entered.wait()
            transport.close(); task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
            await asyncio.sleep(0)
            replay = await c.CommandAdapter(receiver, store, store.value, transport=transport).command(request, None)
            assert not replay["accepted"] and replay["status"] == "consumed_outcome_unknown"
            assert errors == [] and transport.pending == {} and cloud.handlers == []
        finally: loop.set_exception_handler(previous)
    asyncio.run(run())


def test_sole_hook_owner_and_teardown_preserve_vendor_and_later_hooks():
    async def run():
        _, receiver, cloud, _, hass, first, request = fixture()
        original = cloud._process_ws_msg
        first._bind(request["device_id"])
        second = s.SonoffTransport(hass, receiver, version_reader=lambda: "3.13.3")
        with pytest.raises(ValueError, match="hook_owned"): second._bind(request["device_id"])
        await cloud._process_ws_msg({"action": "update", "deviceid": request["device_id"], "params": {}})
        assert len(cloud.frames) == 1
        second.close(); first.close()
        assert cloud._process_ws_msg == original and cloud.handlers == []
    asyncio.run(run())


@pytest.mark.parametrize("first_mode,second_mode", [(a,b) for a in ("native","mqtt","cloud") for b in ("native","mqtt","cloud")])
def test_same_attempt_cannot_resend_across_all_three_existing_modes(monkeypatch, first_mode, second_mode):
    from tests.test_rootline_ha_reported_command import setup as mqtt_setup
    from tests.test_rootline_ha_command_adapter import Session
    async def run():
        reported, direct, mqtt_hass, request, store, state, now = mqtt_setup(monkeypatch)
        _, _, cloud, _, cloud_hass, transport, _ = fixture()
        direct.receiver.availability = {}
        direct.receiver.state.config["sonoff_entry_id"] = transport.entry_id
        transport.receiver = direct.receiver
        native = Session()
        async def call(mode):
            if mode == "mqtt": return await reported.command(request, mqtt_hass)
            direct.transport = transport if mode == "cloud" else None
            return await direct.command(request, native)
        first = await call(first_mode)
        assert first["accepted"]
        before = (len(native.calls), state["calls"], len(cloud.sent))
        if (first_mode == "mqtt") != (second_mode == "mqtt"):
            with pytest.raises(ValueError): await call(second_mode)
        else: assert await call(second_mode) == first
        assert (len(native.calls),state["calls"],len(cloud.sent)) == before
        transport.close()
    asyncio.run(run())


def test_existing_floor_and_unknown_record_loading_are_preserved():
    async def run():
        now, receiver, cloud, _, _, transport, request = fixture()
        store = Store(); adapter = c.CommandAdapter(receiver, store, transport=transport)
        first = request
        for i in range(13):
            request = {**first, "attempt_id": f"execution:OFF:{i+1}", "issued_at": now[0].isoformat(),
                "expires_at": (now[0]+timedelta(seconds=30)).isoformat()}
            assert (await adapter.command(request,None))["accepted"]
            now[0] += timedelta(seconds=1)
        persisted = deepcopy(store.value)
        restored = c.CommandAdapter(receiver,store,persisted,transport=transport)
        assert restored.ledger == persisted and len(persisted["devices"][first["device_id"]]["attempts"]) == 12
        count = len(cloud.sent)
        with pytest.raises(ValueError,match="retired"): await restored.command(first,None)
        assert len(cloud.sent) == count
        transport.close()
    asyncio.run(run())


@pytest.mark.parametrize("ha_version,zc_version", [("2026.8.3","0.150.0"),("2026.12.2","0.154.0")])
def test_actual_setup_cloud_route_preserves_both_existing_ledgers(monkeypatch,tmp_path,ha_version,zc_version):
    from tests.test_rootline_ha_observer import setup_component, setup_state
    module,hass,registered,stores,listeners,stops = setup_component(monkeypatch,tmp_path,ha_version,zc_version)
    _,state = setup_state(); state.config.update(command_transport="sonoff_cloud",sonoff_entry_id="entry-12345678")
    _,_,cloud,registry,cloud_hass,_,_ = fixture()
    hass.config_entries = cloud_hass.config_entries
    hass.data["sonoff"] = cloud_hass.data["sonoff"]
    async def run():
        assert await module.async_setup(hass,{module.DOMAIN:state.config}) is True
        runtime=hass.data[module.DOMAIN]; transport=runtime["transport"];transport.version_reader=lambda:"3.13.3"
        assert runtime["command_adapter"].transport is transport
        assert runtime["command_adapter"].reported_adapter is runtime["reported_adapter"]
        assert [x.key for x in stores] == ["rootline_observer_sequence","rootline_observer_commands","rootline_observer_reported_commands"]
        assert registered == ["snapshot","query","command","reported_command"]
        assert await transport.query("100204e9bc") == "query_provider_reported"
        assert len(cloud.sent) == 1 and cloud.sent[0][1] is None
        await stops[0][1](None)
        assert transport.closed and cloud.handlers == [] and not listeners
    asyncio.run(run())


def test_backend_selected_platform_and_entry_disambiguate_unchanged_mqtt_entities():
    from tests.test_rootline_home_assistant import debug_fixture,ENV,NOW
    from modules.telemetry import rootline_home_assistant as ha
    devices,entities,states,debug=debug_fixture(); identity="100204e9bc";entry="entry-12345678"
    cloud_device={**devices[0],"id":"cloud-device","identifiers":[["sonoff",identity]],"config_entries":[entry]}
    cloud_entities=[{**e,"platform":"sonoff","entity_id":f"switch.cloud_{i}","unique_id":f"{identity}_{i}",
        "device_id":"cloud-device","config_entry_id":entry} for i,e in enumerate(entities,1)]
    devices.append(cloud_device);entities.extend(cloud_entities); calls=[]
    class Client:
        def __init__(self,env):self.env=env
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def request(self,kind,**kw):
            calls.append(kind)
            if kind=="config/device_registry/list":return devices
            if kind=="config/entity_registry/list":return entities
            if kind=="mqtt/device/debug_info":return debug
            cloud=self.env.get("ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT")=="sonoff_cloud"
            return {"contract_version":"rootline_sonoff_observation.v1","device_id":identity,"model":"4CHPROR3","uiid":4,
                "control_commands":0,"generated_at":NOW.isoformat(),"maximum_age_seconds":60,"observer_epoch":"a"*32,
                "source_authentication":"authenticated_ewelink_cloud" if cloud else "unauthenticated_sonoff_lan_protocol",
                "transport":"sonoff_cloud" if cloud else "sonoff_lan","sonoff_entry_id":entry,"channels":[],
                "command_capability":{"contract_version":"rootline_controller_command.v1","available":True,"transport":"sonoff_cloud","physical_state_proof":False},
                "reported_command_capability":{"contract_version":"rootline_ha_reported_command.v1","available":True,"physical_state_proof":False}}
    old=ha.read_command_route(identity,environ={**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_PATH":"mqtt_reported"},now=NOW,client_factory=Client)
    assert old["command_route_ready"] and [x["entity_id"] for x in old["channels"]]==[f"switch.renamed_{i}" for i in range(1,5)]
    assert "mqtt/device/debug_info" in calls;calls.clear()
    selected={**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud","ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":entry}
    new=ha.read_command_route(identity,environ=selected,now=NOW,client_factory=Client)
    assert new["command_route_ready"] and [x["entity_id"] for x in new["channels"]]==[f"switch.cloud_{i}" for i in range(1,5)]
    assert "mqtt/device/debug_info" not in calls
    entities.append(deepcopy(cloud_entities[0]))
    with pytest.raises(ha.HomeAssistantUnavailable):ha.read_command_route(identity,environ=selected,now=NOW,client_factory=Client)
    with pytest.raises(ha.HomeAssistantUnavailable):ha.read_command_route(identity,environ={**selected,"ROOTLINE_HOME_ASSISTANT_COMMAND_PATH":"mqtt_reported"},now=NOW,client_factory=Client)


@pytest.mark.parametrize("field,value", [
    ("channel",True),("command_error",False),("query_error",False),("command_sequence","old"),
    ("query_sequence","0"),("query_sequence",True),("sonoff_entry_id","wrong"),
    ("observer_epoch","z"*32),("command_response_digest","z"*64),
    ("received_at","2026-11-28T08:01:00+00:00"),
])
def test_actual_backend_typed_consumer_accepts_real_adapter_and_rejects_damaged_cloud_proof(field,value):
    from modules.telemetry.rootline_command_acceptance import sonoff_provider_confirmed
    async def run():
        _,receiver,_,_,_,transport,request=fixture()
        result=await c.CommandAdapter(receiver,Store(),transport=transport).command(request,None)
        assert sonoff_provider_confirmed(result) is True
        bad=deepcopy(result);bad["provider_confirmation"][field]=value
        assert sonoff_provider_confirmed(bad) is False
        transport.close()
    asyncio.run(run())


def test_actual_backend_send_state_uses_maintained_reply_and_preserves_old_entity_mapping():
    from tests.test_rootline_home_assistant import debug_fixture,ENV
    from modules.telemetry import rootline_home_assistant as ha
    from modules.telemetry.rootline_command_acceptance import controller_accepted
    devices,entities,_,_=debug_fixture();identity="100204e9bc";entry="entry-12345678"
    old=deepcopy((devices,entities))
    devices.append({**devices[0],"id":"cloud-device","identifiers":[["sonoff",identity]],"config_entries":[entry]})
    entities.extend([{**e,"platform":"sonoff","entity_id":f"switch.cloud_{i}","unique_id":f"{identity}_{i}",
        "device_id":"cloud-device","config_entry_id":entry} for i,e in enumerate(old[1],1)])
    now,receiver,cloud,_,_,transport,_=fixture();store=Store();calls=[]
    class Client:
        def __init__(self,env):pass
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def request(self,kind,**kw):
            calls.append(kind)
            if kind=="config/device_registry/list":return devices
            if kind=="config/entity_registry/list":return entities
            assert kind=="rootline_observer/command"
            now[0]=datetime.fromisoformat(kw["issued_at"])
            return asyncio.run(c.CommandAdapter(receiver,store,transport=transport).command(kw,None))
    receipt=ha.send_state(environ={**ENV,"ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT":"sonoff_cloud",
        "ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID":entry},device_id=identity,channel=1,state="OFF",
        idempotency_key="execution:OFF:1",client_factory=Client)
    assert receipt["accepted_unambiguous"] is True and receipt["entity_id"]=="switch.cloud_1"
    assert controller_accepted(receipt,{"execution_id":"execution","device_id":identity,"channel":1,
        "claimed_at":receipt["command_attempted_at"]},"OFF") is True
    assert calls==["config/device_registry/list","config/entity_registry/list","rootline_observer/command"]
    assert devices[0]==old[0][0] and entities[:4]==old[1]
    assert len(cloud.sent)==2 and cloud.sent[1][1] is None
    transport.close()


@pytest.mark.parametrize("change",["expiry","account"])
def test_existing_vendor_throttle_finishes_before_final_send_guard(change):
    import time
    async def run():
        now,receiver,cloud,_,_,transport,request=fixture()
        request={**request,"state":"ON","attempt_id":"execution:ON"}
        cloud.last_ts=time.time()
        task=asyncio.create_task(c.CommandAdapter(receiver,Store(),transport=transport).command(request,None))
        await asyncio.sleep(0.01)
        if change=="expiry":now[0]+=timedelta(seconds=31)
        else:cloud.auth["user"]["apikey"]="SYNTHETIC-OTHER"
        result=await task
        assert result["accepted"] is False and result["controller_command_attempted"] is False
        assert cloud.sent==[]
        transport.close()
    asyncio.run(run())



def test_competing_vendor_sender_extends_existing_throttle_before_final_guard():
    import time
    async def run():
        _,receiver,cloud,_,_,transport,request=fixture()
        cloud.last_ts=time.time();sent=cloud.send
        async def send(*a,**k):
            assert cloud.last_ts+0.1-time.time()<=0
            return await sent(*a,**k)
        cloud.send=send
        task=asyncio.create_task(c.CommandAdapter(receiver,Store(),transport=transport).command(request,None))
        await asyncio.sleep(0.01);cloud.last_ts=time.time()+0.01
        assert (await task)["accepted"] is True
        transport.close()
    asyncio.run(run())


def test_wallclock_backstep_after_synchronous_mark_refuses_before_vendor_wait(monkeypatch):
    async def run():
        _,_,cloud,_,_,transport,request=fixture()
        wall=[10.0];cloud.last_ts=9.0
        monkeypatch.setattr(s.time,"time",lambda:wall[0])
        def mark():wall[0]=5.0
        with pytest.raises(ValueError,match="throttle_changed"):
            await transport.execute(request,mark)
        assert cloud.sent==[] and transport.pending=={}
        transport.close()
    asyncio.run(run())


# SonoffLAN3.13.3/3f329db maps UIID138 to Switch1=XSwitches(channel=0,uid=1).
# Cached dd4c diagnostics export only four valid outlet shapes, no state values.
# Every on/off value below is SYNTHETIC; it is not a controller observation.
def _minir4_vendor_vector(outlet0="off"):
    return {"switches": [{"outlet": 0, "switch": outlet0},
                         {"outlet": 1, "switch": "on"},
                         {"outlet": 2, "switch": "off"},
                         {"outlet": 3, "switch": "on"}]}


def _minir4_fixture(state="OFF"):
    now, receiver, cloud, registry, hass, transport, request = fixture()
    request = {**request, "device_id": "1002851416", "channel": 1, "state": state}
    assert registry.devices[request["device_id"]]["extra"]["uiid"] == 138
    assert registry.devices[request["device_id"]]["productModel"] == "MINIR4"
    cloud.transform = lambda frame, query: ({**frame, "params": _minir4_vendor_vector(state.lower())}
                                           if query else frame)
    return now, receiver, cloud, registry, hass, transport, request


@pytest.mark.parametrize("state", ["on", "off"])
def test_minir4_vendor_switch1_decodes_only_root_channel1_from_actual_four_outlet_shape(state):
    from itertools import permutations
    params = _minir4_vendor_vector(state)
    for ordered in permutations(params["switches"]):
        assert s.outputs("1002851416", {"switches": list(ordered)}) == {1: state.upper()}
    assert s.outputs("1002851416", {"switches": [{"outlet": 0, "switch": state}]}) == {1: state.upper()}
    # This closed vendor profile has no scalar; ambiguous dual representations
    # are rejected even if the scalar happens to agree with outlet0.
    for scalar in ("on", "off"):
        with pytest.raises(ValueError, match="cloud_query_state_invalid"):
            s.outputs("1002851416", {**params, "switch": scalar})


@pytest.mark.parametrize("params", [
    None, {}, {"switch": "off"}, {"switches": None}, {"switches": {}}, {"switches": []},
    {"switches": [{"outlet": 1, "switch": "off"}]},
    {"switches": [{"outlet": 0, "switch": "off"}, {"outlet": 0, "switch": "on"}]},
    {"switches": [{"outlet": 0, "switch": "off"}, {"outlet": 1, "switch": "on"},
                  {"outlet": 1, "switch": "off"}]},
    {"switches": [{"outlet": -1, "switch": "off"}]},
    {"switches": [{"outlet": 0, "switch": "off"}, {"outlet": 4, "switch": "on"}]},
    {"switches": [{"outlet": False, "switch": "off"}]},
    {"switches": [{"outlet": 0.0, "switch": "off"}]},
    {"switches": [{"outlet": "0", "switch": "off"}]},
    {"switches": [{"outlet": 0, "switch": "OFF"}]},
    {"switches": [{"outlet": 0, "switch": False}]},
    {"switches": [{"outlet": 0, "switch": "off"}, None]},
    {"switches": [{"outlet": 0, "switch": "off"}] * 5},
])
def test_minir4_vector_rejects_missing_duplicate_out_of_range_and_malformed_rows(params):
    with pytest.raises(ValueError, match="cloud_query_state_"):
        s.outputs("1002851416", params)


@pytest.mark.parametrize("state", ["ON", "OFF"])
def test_minir4_full_command_emits_only_vendor_outlet0_then_correlated_query_and_no_replay(state):
    async def run():
        _, receiver, cloud, _, _, transport, request = _minir4_fixture(state)
        store = Store()
        adapter = c.CommandAdapter(receiver, store, transport=transport)
        result = await adapter.command(request, None)
        assert result["accepted"] is True and len(cloud.sent) == 2
        assert cloud.sent[0][1] == {"switches": [{"outlet": 0, "switch": state.lower()}]}
        assert cloud.sent[1][1] is None and cloud.sent[0][2] != cloud.sent[1][2]
        proof = result["provider_confirmation"]
        assert proof["device_id"] == "1002851416" and proof["channel"] == 1 and proof["state"] == state
        assert proof["command_sequence"] == cloud.sent[0][2] and proof["query_sequence"] == cloud.sent[1][2]
        snapshot = transport.snapshot("1002851416")
        assert len(snapshot["channels"]) == 1 and snapshot["channels"][0]["channel"] == 1
        assert snapshot["channels"][0]["state"] == state and snapshot["channels"][0]["fresh"] is True
        replay = await c.CommandAdapter(receiver, store, store.value, transport=transport).command(request, None)
        assert replay == result and len(cloud.sent) == 2
        transport.close()
    asyncio.run(run())


@pytest.mark.parametrize("channel", [True, False, None, 0, 2, 3, 4, 1.0, "1"])
def test_minir4_direct_transport_rejects_every_noninteger_or_nonchannel1_before_bind_or_send(channel):
    async def run():
        _, _, cloud, _, _, transport, request = _minir4_fixture()
        marks = []
        with pytest.raises(ValueError, match="command_channel_not_allowed"):
            await transport.execute({**request, "channel": channel}, lambda: marks.append(True))
        assert marks == [] and cloud.sent == [] and transport.generation is None
        transport.close()
    asyncio.run(run())


def test_minir4_final_before_send_callback_is_preserved_and_expiry_still_prevents_any_send():
    async def run():
        now, _, cloud, _, _, transport, request = _minir4_fixture()
        marks = []
        def expire():
            marks.append(len(cloud.sent))
            now[0] = datetime.fromisoformat(request["expires_at"]) + timedelta(microseconds=1)
        with pytest.raises(ValueError, match="command_request_expired"):
            await transport.execute(request, expire)
        assert marks == [0] and cloud.sent == [] and transport.pending == {}
        transport.close()
    asyncio.run(run())


@pytest.mark.parametrize("params", [
    {"switch": "off"},
    {"switch": "on", "switches": [{"outlet": 0, "switch": "off"}]},
    {"switch": "off", "switches": [{"outlet": 0, "switch": "off"}]},
    {"switches": [{"outlet": 1, "switch": "off"}]},
    {"switches": [{"outlet": 0, "switch": "off"}, {"outlet": 0, "switch": "off"}]},
])
def test_minir4_invalid_correlated_vector_never_confirms_and_owned_attempt_remains_consumed(params):
    async def run():
        _, receiver, cloud, _, _, transport, request = _minir4_fixture()
        cloud.transform = lambda frame, query: {**frame, "params": deepcopy(params)} if query else frame
        store = Store();adapter = c.CommandAdapter(receiver, store, transport=transport)
        task = asyncio.create_task(adapter.command(request, None))
        for _ in range(8):await asyncio.sleep(0)
        if not task.done():task.cancel()
        try:
            result = await task
            assert result["accepted"] is False
        except asyncio.CancelledError:pass
        assert len(cloud.sent) == 2
        count = len(cloud.sent)
        replay = await c.CommandAdapter(receiver, store, store.value, transport=transport).command(request, None)
        assert replay["accepted"] is False and len(cloud.sent) == count
        assert transport.snapshot("1002851416")["channels"][0]["state"] == "Unknown"
        transport.close()
    asyncio.run(run())


def test_minir4_readonly_query_accepts_vector_without_command_or_cached_state_freshening():
    async def run():
        now, _, cloud, _, _, transport, request = _minir4_fixture()
        assert transport.snapshot("1002851416")["channels"][0]["fresh"] is False
        assert await transport.query("1002851416") == "query_provider_reported"
        assert len(cloud.sent) == 1 and cloud.sent[0][1] is None
        assert transport.snapshot("1002851416")["channels"][0]["state"] == "OFF"
        now[0] += timedelta(seconds=s.MAX_AGE + 1)
        assert transport.snapshot("1002851416")["channels"][0]["state"] == "Unknown"
        assert len(cloud.sent) == 1
        transport.close()
    asyncio.run(run())
