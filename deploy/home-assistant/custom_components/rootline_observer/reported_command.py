"""Durable HA service attempts with explicitly non-physical add-on reports."""
import asyncio
from copy import deepcopy
import json
import re

from .command import CHANNELS, timestamp, validate
from .protocol import digest, need

VERSION = "rootline_ha_reported_command.v1"


def binding(hass, identity, channel):
    from homeassistant.helpers import device_registry, entity_registry
    devices = device_registry.async_get(hass).devices.values()
    matches = [d for d in devices if ("mqtt", identity) in d.identifiers]
    need(len(matches) == 1, "reported_device_binding_invalid")
    device = matches[0]
    need(device.manufacturer == "SONOFF" and device.model == (
        "MINIR4" if identity == "1002851416" else "4CHPROR3")
        and device.disabled_by is None, "reported_device_binding_invalid")
    suffix = "power" if identity == "1002851416" else f"toggle_{channel}"
    unique = f"switch.{identity}_{suffix}"
    matches = [e for e in entity_registry.async_get(hass).entities.values()
        if e.platform == "mqtt" and e.unique_id == unique]
    need(len(matches) == 1, "reported_entity_binding_invalid")
    entity = matches[0]
    need(entity.device_id == device.id and entity.disabled_by is None
        and re.fullmatch(r"switch\.[a-z0-9_]+", entity.entity_id), "reported_entity_binding_invalid")
    return entity.entity_id, f"cube2ha/switch/{identity}/{suffix}/state"


class ReportedCommandAdapter:
    """Separate typed ledger; shared locks and cross-ledger retirement fences."""
    def __init__(self, receiver, store, direct, persisted=None):
        self.receiver, self.store, self.direct = receiver, store, direct
        self.failed = False
        self.ledger = deepcopy(persisted) if persisted is not None else {"version": VERSION, "devices": {}}
        need(isinstance(self.ledger, dict) and self.ledger.get("version") == VERSION
            and isinstance(self.ledger.get("devices"), dict), "reported_store_invalid")
        for identity, bucket in self.ledger["devices"].items():
            need(identity in CHANNELS and isinstance(bucket, dict)
                and isinstance(bucket.get("attempts"), dict) and len(bucket["attempts"]) <= 12,
                "reported_store_invalid")
            timestamp(bucket["floor"])
            for key, record in bucket["attempts"].items():
                result = record["result"]
                original = {k: result[k] for k in ("device_id", "channel", "state", "attempt_id", "issued_at", "expires_at")}
                validate(original, timestamp(original["issued_at"]))
                need(key == original["attempt_id"] and identity == original["device_id"]
                    and record["binding"] == digest(original) and result["version"] == VERSION
                    and result.get("physical_state_proof") is False
                    and result.get("confirmation_scope") == "ha_service_and_addon_report"
                    and "controller_acceptance" not in result
                    and timestamp(result["issued_at"]) <= timestamp(result["consumed_at"]) <= timestamp(result["expires_at"])
                    and type(result.get("accepted")) is bool, "reported_store_invalid")
                if result["accepted"]:
                    suffix = "power" if identity == "1002851416" else f"toggle_{original['channel']}"
                    need(result.get("status") == "ha_report_confirmed"
                        and isinstance(result.get("entity_id"), str)
                        and re.fullmatch(r"switch\.[a-z0-9_]+", result["entity_id"])
                        and result.get("topic") == f"cube2ha/switch/{identity}/{suffix}/state"
                        and result.get("mqtt_retained") is False
                        and result.get("service_command_attempted") is True
                        and timestamp(result["consumed_at"]) <= timestamp(result["service_started_at"])
                        <= timestamp(result["reported_at"]) <= timestamp(result["expires_at"])
                        and timestamp(result["service_started_at"]) <= timestamp(result["service_completed_at"])
                        <= timestamp(result["expires_at"])
                        and re.fullmatch(r"[0-9a-f]{64}", result["report_digest"]), "reported_store_invalid")
                else:
                    need(result.get("status") in {"consumed_outcome_unknown", "ha_report_unproven"}
                        and (result.get("service_command_attempted") is None
                            or type(result.get("service_command_attempted")) is bool), "reported_store_invalid")

    def blocks_direct(self, request):
        issued = timestamp(request["issued_at"])
        return self.failed or any(request["attempt_id"] in b["attempts"]
            or issued <= timestamp(b["floor"]) for b in self.ledger["devices"].values())

    async def save(self, candidate):
        try:
            await self.store.async_save(candidate)
        except BaseException:
            self.failed = True
            raise
        self.ledger = candidate

    async def command(self, request, hass):
        from homeassistant.components import mqtt
        from homeassistant.core import callback
        identity, issued = validate(request, self.receiver.state.utcnow())
        need(identity in self.receiver.state.config["devices"], "device_not_allowed")
        async with self.direct.locks[identity]:
            validate(request, self.receiver.state.utcnow())
            need(not self.failed and not self.direct.failed and not self.receiver.closed, "reported_adapter_unavailable")
            async with self.direct.storage_lock:
                validate(request, self.receiver.state.utcnow())
                for bucket in self.direct.ledger["devices"].values():
                    need(request["attempt_id"] not in bucket["attempts"] and issued > timestamp(bucket["floor"]),
                        "reported_cross_mode_attempt_retired")
                candidate = deepcopy(self.ledger)
                for bucket in candidate["devices"].values():
                    old = bucket["attempts"].get(request["attempt_id"])
                    if old is not None:
                        need(old["binding"] == digest(request), "reported_attempt_conflict")
                        return deepcopy(old["result"])
                    need(issued > timestamp(bucket["floor"]), "reported_attempt_retired")
                bucket = candidate["devices"].setdefault(identity, {"floor": "1970-01-01T00:00:00+00:00", "attempts": {}})
                if len(bucket["attempts"]) >= 12:
                    oldest = min(bucket["attempts"], key=lambda k: bucket["attempts"][k]["result"]["issued_at"])
                    removed = bucket["attempts"].pop(oldest)
                    bucket["floor"] = max(timestamp(bucket["floor"]), timestamp(removed["result"]["issued_at"])).isoformat()
                    need(issued > timestamp(bucket["floor"]), "reported_attempt_retired")
                result = {"version": VERSION, **request, "accepted": False,
                    "status": "consumed_outcome_unknown", "consumed_at": self.receiver.state.utcnow().isoformat(),
                    "service_command_attempted": None, "physical_state_proof": False,
                    "confirmation_scope": "ha_service_and_addon_report"}
                bucket["attempts"][request["attempt_id"]] = {"binding": digest(request), "result": result}
                await self.save(candidate)
            result = deepcopy(result)
            result["service_command_attempted"] = False
            unsubscribe = None
            unsubscribe_status = None
            try:
                entity, topic = binding(hass, identity, request["channel"])
                result.update(entity_id=entity, topic=topic)
                changed = asyncio.Event()
                latest = None
                started = None
                @callback
                def report(message):
                    nonlocal latest
                    received = self.receiver.state.utcnow()
                    if started is None or received < started or message.topic != topic:
                        return
                    try:
                        payload = json.loads(message.payload)
                        valid = (message.retain is False and isinstance(payload, dict)
                            and payload.get("state") == request["state"])
                    except (TypeError, ValueError):
                        valid = False
                    latest = {"valid": valid, "at": received, "digest": digest({
                        "topic": message.topic, "payload": message.payload, "retain": message.retain})}
                    changed.set()
                expires = timestamp(request["expires_at"])
                async with asyncio.timeout(max(0, (expires-self.receiver.state.utcnow()).total_seconds())):
                    unsubscribe = await mqtt.async_subscribe(hass, topic, report, qos=0)
                    ready = asyncio.Event()
                    # HA 2026.8.3 queues subscriptions; await broker readiness.
                    # client.py async_on_subscribe_done is a synchronous callback API.
                    unsubscribe_status = mqtt.async_on_subscribe_done(hass, topic, qos=0,
                        on_subscribe_status=ready.set)
                    await ready.wait()
                    need(binding(hass, identity, request["channel"]) == (entity, topic), "reported_binding_changed")
                    need(not self.receiver.closed and self.receiver.state.utcnow() < expires, "command_request_expired")
                    started = self.receiver.state.utcnow()
                    result.update(service_started_at=started.isoformat(), service_command_attempted=True)
                    await hass.services.async_call("switch", "turn_on" if request["state"] == "ON" else "turn_off",
                        {"entity_id": entity}, blocking=True)
                    result["service_completed_at"] = self.receiver.state.utcnow().isoformat()
                    await changed.wait()
                    await asyncio.sleep(0)
                    need(latest is not None and latest["valid"] and latest["at"] <= expires
                        and self.receiver.state.utcnow() <= expires and not self.receiver.closed
                        and binding(hass, identity, request["channel"]) == (entity, topic), "reported_state_unproven")
                    result.update(accepted=True, status="ha_report_confirmed", mqtt_retained=False,
                        reported_at=latest["at"].isoformat(), report_digest=latest["digest"])
            except asyncio.CancelledError:
                raise
            except Exception:
                result.update(accepted=False, status="ha_report_unproven")
            finally:
                if unsubscribe_status is not None:
                    unsubscribe_status()
                if unsubscribe is not None:
                    unsubscribe()
            async with self.direct.storage_lock:
                candidate = deepcopy(self.ledger)
                candidate["devices"][identity]["attempts"][request["attempt_id"]]["result"] = result
                await self.save(candidate)
            return deepcopy(result)
