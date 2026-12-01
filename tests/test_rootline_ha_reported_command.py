"""Actual durable adapter with HA-shaped registry/service/MQTT doubles; no sockets."""
import asyncio
from copy import deepcopy
import importlib
import sys
import types

import pytest

from tests.test_rootline_ha_command_adapter import fixture, Store, c, package

r = importlib.import_module(package.__name__ + ".reported_command")


def setup(monkeypatch, mode="good"):
    now, receiver, store, request = fixture()
    state = {"calls": 0, "unsubscribed": False, "callback": None}
    device = types.SimpleNamespace(id="device", identifiers={("mqtt", request["device_id"])},
        manufacturer="SONOFF", model="4CHPROR3", disabled_by=None)
    entity = types.SimpleNamespace(entity_id="switch.injector", device_id="device", platform="mqtt",
        unique_id="switch.100204d497_toggle_1", disabled_by=None)
    def emit(payload=None, retain=False, topic=None):
        state["callback"](types.SimpleNamespace(topic=topic or state["topic"], retain=retain,
            payload=payload if payload is not None else '{"state":"OFF"}'))
    async def subscribe(hass, topic, callback, qos):
        state.update(callback=callback, topic=topic)
        if mode == "presend": emit()
        return lambda: state.update(unsubscribed=True)
    async def call(domain, service, data, blocking):
        assert domain == "switch" and service == "turn_off" and data == {"entity_id": "switch.injector"} and blocking
        state["calls"] += 1
        if mode == "cancel": raise asyncio.CancelledError()
        if mode != "presend":
            emit('{"state":"ON"}' if mode == "wrong" else None, retain=mode == "retained")
        if mode == "contradiction": emit('{"state":"ON"}')
        if mode == "failure": raise RuntimeError("service failed")
        if mode == "binding": entity.unique_id = "changed"
    def subscribe_done(hass, topic, qos, on_subscribe_status):
        if mode != "subscription_timeout":
            asyncio.get_running_loop().call_soon(on_subscribe_status)
        return lambda: None
    modules = {
        "homeassistant": types.ModuleType("homeassistant"),
        "homeassistant.components": types.SimpleNamespace(mqtt=types.SimpleNamespace(async_subscribe=subscribe,
            async_on_subscribe_done=subscribe_done)),
        "homeassistant.core": types.SimpleNamespace(callback=lambda f: f),
        "homeassistant.helpers": types.SimpleNamespace(
            device_registry=types.SimpleNamespace(async_get=lambda h: types.SimpleNamespace(devices={"device":device})),
            entity_registry=types.SimpleNamespace(async_get=lambda h: types.SimpleNamespace(entities={"switch.injector":entity}))),
    }
    for name, module in modules.items(): monkeypatch.setitem(sys.modules, name, module)
    direct = c.CommandAdapter(receiver, Store())
    adapter = r.ReportedCommandAdapter(receiver, store, direct)
    direct.reported_adapter = adapter
    hass = types.SimpleNamespace(services=types.SimpleNamespace(async_call=call))
    return adapter, direct, hass, request, store, state, now


def test_reported_success_and_restart_replay(monkeypatch):
    async def run():
        adapter, direct, hass, request, store, state, _ = setup(monkeypatch)
        result = await adapter.command(request, hass)
        assert result["accepted"] and result["status"] == "ha_report_confirmed"
        assert result["physical_state_proof"] is False and "controller_acceptance" not in result
        resumed = r.ReportedCommandAdapter(adapter.receiver, store, direct, store.value)
        assert await resumed.command(request, hass) == result
        assert state["calls"] == 1 and state["unsubscribed"]
        with pytest.raises(Exception): await direct.command(request, None)
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["wrong", "retained", "contradiction", "failure", "binding", "presend"])
def test_unproven_report_never_accepts(monkeypatch, mode):
    async def run():
        adapter, _, hass, request, _, state, now = setup(monkeypatch, mode)
        if mode == "presend":
            from datetime import timedelta
            request["expires_at"] = (now[0]+timedelta(milliseconds=100)).isoformat()
        result = await adapter.command(request, hass)
        assert not result["accepted"] and state["calls"] == 1 and state["unsubscribed"]
        assert await adapter.command(request, hass) == result
        assert state["calls"] == 1
    asyncio.run(run())


def test_cancel_consumes_before_send_and_restart_never_replays(monkeypatch):
    async def run():
        adapter, direct, hass, request, store, state, _ = setup(monkeypatch, "cancel")
        with pytest.raises(asyncio.CancelledError): await adapter.command(request, hass)
        resumed = r.ReportedCommandAdapter(adapter.receiver, store, direct, store.value)
        result = await resumed.command(request, hass)
        assert not result["accepted"] and result["status"] == "consumed_outcome_unknown"
        assert state["calls"] == 1 and state["unsubscribed"]
    asyncio.run(run())


def test_conflicting_binding_rejected(monkeypatch):
    async def run():
        adapter, _, hass, request, _, state, _ = setup(monkeypatch)
        await adapter.command(request, hass)
        with pytest.raises(Exception): await adapter.command({**request, "channel": 2}, hass)
        assert state["calls"] == 1
    asyncio.run(run())


def test_subscription_must_be_ready_before_service(monkeypatch):
    async def run():
        from datetime import timedelta
        adapter, _, hass, request, _, state, now = setup(monkeypatch, "subscription_timeout")
        request["expires_at"] = (now[0]+timedelta(milliseconds=100)).isoformat()
        result = await adapter.command(request, hass)
        assert not result["accepted"] and result["service_command_attempted"] is False
        assert state["calls"] == 0 and state["unsubscribed"]
    asyncio.run(run())


def test_failed_durable_claim_never_sends(monkeypatch):
    async def run():
        adapter, _, hass, request, store, state, _ = setup(monkeypatch)
        async def fail(value): raise OSError("disk")
        store.async_save = fail
        with pytest.raises(OSError): await adapter.command(request, hass)
        assert adapter.failed and state["calls"] == 0
    asyncio.run(run())


def test_concurrent_identical_attempt_sends_once(monkeypatch):
    async def run():
        adapter, _, hass, request, _, state, _ = setup(monkeypatch)
        first, second = await asyncio.gather(adapter.command(request, hass), adapter.command(request, hass))
        assert first == second and first["accepted"] and state["calls"] == 1
    asyncio.run(run())


def test_direct_attempt_cannot_be_replayed_via_reported_mode(monkeypatch):
    async def run():
        from tests.test_rootline_ha_command_adapter import Session
        adapter, direct, hass, request, _, state, _ = setup(monkeypatch)
        assert (await direct.command(request, Session()))["accepted"]
        with pytest.raises(Exception): await adapter.command(request, hass)
        assert state["calls"] == 0
    asyncio.run(run())


@pytest.mark.parametrize("field,value", [("confirmation_scope", "controller_ack"),
    ("entity_id", None), ("entity_id", "light.wrong"), ("topic", "wrong/state"),
    ("physical_state_proof", True), ("consumed_at", "2026-11-28T00:00:00+00:00"),
    ("controller_acceptance", {}), ("consumed_at", None)])
def test_malformed_persisted_success_is_rejected(monkeypatch, field, value):
    async def run():
        adapter, direct, hass, request, store, _, _ = setup(monkeypatch)
        await adapter.command(request, hass)
        persisted = deepcopy(store.value)
        persisted["devices"][request["device_id"]]["attempts"][request["attempt_id"]]["result"][field] = value
        with pytest.raises(Exception): r.ReportedCommandAdapter(adapter.receiver, store, direct, persisted)
    asyncio.run(run())


@pytest.mark.parametrize("lock_name", ["device", "storage"])
def test_expiry_waiting_for_lock_does_not_consume_or_send(monkeypatch, lock_name):
    async def run():
        from datetime import timedelta
        adapter, direct, hass, request, store, state, now = setup(monkeypatch)
        lock = direct.locks[request["device_id"]] if lock_name == "device" else direct.storage_lock
        await lock.acquire()
        pending = asyncio.create_task(adapter.command(request, hass))
        await asyncio.sleep(0)
        now[0] += timedelta(seconds=31)
        lock.release()
        with pytest.raises(Exception): await pending
        assert state["calls"] == 0 and store.value is None and not adapter.ledger["devices"]
    asyncio.run(run())
