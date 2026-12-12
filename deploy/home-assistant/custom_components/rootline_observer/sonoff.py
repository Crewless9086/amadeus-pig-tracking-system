"""Pinned SonoffLAN cloud transport, using its existing authenticated session.

Only correlated raw query replies supply state. The vendor dispatcher still sees
its original frame, unchanged. ROOTLINE retains all programme/attempt ownership.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
import inspect
import math
import re
import time
import uuid

from .command import CHANNELS, timestamp
from .protocol import DEVICES, MAX_AGE, VERSION, digest, need

TRANSPORT = "sonoff_cloud"
QUALIFIED_VERSION = "3.13.3"
UPSTREAM_COMMIT = "3f329db36477fcc6ebc148db7b35e1187c20097d"


def outputs(identity, params):
    need(isinstance(params, dict), "cloud_query_state_missing")
    if identity == "1002851416":
        need("switch" not in params, "cloud_query_state_invalid")
    rows = params.get("switches")
    need(isinstance(rows, list) and rows, "cloud_query_state_missing")
    need(identity != "1002851416" or len(rows) <= 4, "cloud_query_state_invalid")
    result = {}
    for row in rows:
        need(isinstance(row, dict) and type(row.get("outlet")) is int
             and 0 <= row["outlet"] < 4 and row.get("switch") in ("on", "off")
             and row["outlet"] + 1 not in result, "cloud_query_state_invalid")
        result[row["outlet"] + 1] = row["switch"].upper()
    if identity == "1002851416":
        need(1 in result, "cloud_query_state_missing")
        return {1: result[1]}
    return result


class SonoffTransport:
    """Resolve integration lazily: late login/reload needs no observer restart."""

    def __init__(self, hass, receiver, *, version_reader=None):
        self.hass, self.receiver = hass, receiver
        self.entry_id = receiver.state.config["sonoff_entry_id"]
        self.version_reader = version_reader or self._version
        self.closed = False
        self.cloud = self.original = self.hook = self.generation = None
        self.disconnect = None
        self.account_binding = None
        self.last_sequence = -1
        self.pending = {}
        self.reports = {}
        self.epoch = uuid.uuid4().hex

    def _version(self):
        # Installer separately verifies the exact pinned maintained integration bytes.
        import json
        from pathlib import Path
        import custom_components.sonoff as integration
        return json.loads(Path(integration.__file__).with_name("manifest.json").read_text(encoding="utf-8"))["version"]

    def _resolve(self, identity):
        need(identity in CHANNELS and identity in self.receiver.state.config["devices"]
             and not self.closed and not self.receiver.closed
             and self.version_reader() == QUALIFIED_VERSION, "sonoff_version_unqualified")
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        need(entry is not None and entry.entry_id == self.entry_id and entry.domain == "sonoff"
             and entry.options.get("mode") == "cloud" and entry.state.value == "loaded",
             "sonoff_entry_binding_invalid")
        registry = self.hass.data.get("sonoff", {}).get(self.entry_id)
        need(registry is not None, "sonoff_integration_pending")
        cloud = registry.cloud
        socket = cloud.ws
        need(cloud.online is True and socket is not None and socket.closed is False,
             "sonoff_session_unavailable")
        auth = cloud.auth
        need(isinstance(auth, dict) and isinstance(auth.get("user"), dict)
             and type(auth["user"].get("apikey")) is str and 1 <= len(auth["user"]["apikey"]) <= 256
             and cloud.region in {"cn", "as", "us", "eu"}, "sonoff_account_unavailable")
        # Stable account/region only. Vendor-owned token renewal is not a new account.
        # No credential value is copied, persisted or exposed by this bridge.
        account = digest({"region": cloud.region, "account": auth["user"]["apikey"]})
        if self.account_binding is None:
            self.account_binding = account
        need(account == self.account_binding, "sonoff_account_changed")
        device = registry.devices.get(identity)
        need(isinstance(device, dict) and device.get("deviceid") == identity
             and isinstance(device.get("extra"), dict) and type(device["extra"].get("uiid")) is int
             and device["extra"]["uiid"] == DEVICES[identity][1]
             and device.get("productModel") == DEVICES[identity][0]
             and device.get("brandName") == "SONOFF" and device.get("online") is True, "sonoff_device_binding_invalid")
        return (registry, cloud, socket, entry, account), device

    def _invalidate(self):
        for pending in tuple(self.pending.values()):
            future = pending["future"]
            if not future.done():
                future.set_exception(ValueError("sonoff_connection_changed"))
                # Retrieve for cancellation/close races; awaiting still raises this exception.
                future.exception()
        self.pending.clear()
        self.reports.clear()

    def _detach(self, *, defer_remove=False):
        self._invalidate()
        if self.disconnect is not None:
            remove, self.disconnect = self.disconnect, None
            def safely_remove():
                try:
                    remove()
                except Exception:
                    pass
            if defer_remove:
                asyncio.get_running_loop().call_soon(safely_remove)
            else:
                safely_remove()
        if self.cloud is not None:
            if self.cloud._process_ws_msg is self.hook:
                self.cloud._process_ws_msg = self.original
            if getattr(self.cloud, "_rootline_confirmation_owner", None) is self:
                del self.cloud._rootline_confirmation_owner
        self.cloud = self.original = self.hook = self.generation = None

    def close(self):
        self.closed = True
        self._detach()

    def _bind(self, identity):
        generation, device = self._resolve(identity)
        registry, cloud, socket, _, _ = generation
        if not self._same(generation, self.generation):
            self._detach()
            need(getattr(cloud, "_rootline_confirmation_owner", None) is None,
                 "sonoff_confirmation_hook_owned")
            original = cloud._process_ws_msg
            need(inspect.iscoroutinefunction(original) and inspect.ismethod(original)
                 and original.__func__ is type(cloud)._process_ws_msg, "sonoff_protocol_unqualified")
            self.cloud, self.original, self.generation = cloud, original, generation
            self.epoch = uuid.uuid4().hex
            async def receive(frame):
                try:
                    self._capture(deepcopy(frame), generation)
                except Exception:
                    pass  # Evidence validation can never suppress the unchanged vendor dispatcher.
                return await original(frame)
            self.hook = receive
            cloud._rootline_confirmation_owner = self
            cloud._process_ws_msg = receive
            def changed():
                try:
                    current, _ = self._resolve(identity)
                    valid = self._same(current, generation)
                except Exception:
                    valid = False
                if not valid:
                    self._detach(defer_remove=True)
            self.disconnect = cloud.dispatcher_connect("connected", changed)
        return generation, device

    def _current(self, identity, generation, device=None):
        current, bound = self._resolve(identity)
        need(self._same(current, generation) and self._same(self.generation, generation)
             and current[1]._process_ws_msg is self.hook
             and getattr(current[1], "_rootline_confirmation_owner", None) is self
             and (device is None or bound is device), "sonoff_connection_changed")
        return bound

    def _capture(self, frame, generation):
        if not isinstance(frame, dict) or type(frame.get("sequence")) is not str:
            return
        pending = self.pending.get(frame["sequence"])
        if pending is None or not pending["sent"]:
            return
        future, identity = pending["future"], pending["identity"]
        self._current(identity, generation, pending["device"])
        if future.done():
            return
        if ("action" in frame or "config" in frame or frame.get("deviceid") != identity
                or type(frame.get("error")) is not int or frame["error"] != 0):
            return
        received, mono = self.receiver.state.utcnow(), self._monotonic()
        elapsed = (received - pending["started"]).total_seconds()
        elapsed_mono = mono - pending["monotonic"]
        if (not math.isfinite(elapsed) or not math.isfinite(elapsed_mono)
                or elapsed < 0 or elapsed_mono < 0 or abs(elapsed-elapsed_mono) > 2
                or received > pending["expires"]):
            return
        if pending["query"] and isinstance(frame.get("params"), dict) and "online" in frame["params"]:
            if frame["params"]["online"] is not True:
                return
        states = outputs(identity, frame.get("params")) if pending["query"] else None
        future.set_result((frame, states, received, mono))

    async def _exchange(self, identity, generation, device, params, *, query, expires, before_send=None):
        cloud = generation[1]
        self._current(identity, generation, device)
        sequence = await cloud.sequence()
        self._current(identity, generation, device)
        need(type(sequence) is str and re.fullmatch(r"[0-9]{1,20}", sequence)
             and int(sequence) > self.last_sequence, "sonoff_sequence_invalid")
        self.last_sequence = int(sequence)
        future = asyncio.get_running_loop().create_future()
        self.pending[sequence] = {"future": future, "identity": identity, "device": device,
            "query": query, "started": self.receiver.state.utcnow(), "monotonic": self._monotonic(),
            "expires": expires, "sent": False}
        try:
            # Pinned cloud.send rate-limits on last_ts before its socket write.
            # Wait first so the final permission/expiry callback is not separated
            # from outbound payload construction by that vendor await.
            while True:
                last = cloud.last_ts
                need(type(last) in (int, float) and math.isfinite(last), "sonoff_protocol_unqualified")
                delay = last + 0.1 - time.time()
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
                self._current(identity, generation, device)
                need(self.receiver.state.utcnow() < expires, "command_request_expired")
            self._current(identity, generation, device)
            need(self.receiver.state.utcnow() < expires, "command_request_expired")
            if before_send is not None:
                before_send()
            self._current(identity, generation, device)
            need(self.receiver.state.utcnow() < expires, "command_request_expired")
            # No await follows this final throttle/identity/expiry fence before
            # the pinned send constructs its payload. A clock backstep or a
            # synchronous callback changing the throttle refuses this send.
            last = cloud.last_ts
            need(type(last) in (int, float) and math.isfinite(last)
                 and last + 0.1 - time.time() <= 0, "sonoff_throttle_changed")
            self.pending[sequence]["sent"] = True
            # Pinned session only: no registry.send, LAN fallback, login or implicit query.
            await cloud.send(device, params, sequence=sequence, timeout=0)
            self._current(identity, generation, device)
            frame, states, received, mono = await future
            self._current(identity, generation, device)
            need(received <= expires and self.receiver.state.utcnow() <= expires,
                 "command_request_expired")
            return sequence, frame, states, received, mono
        finally:
            self.pending.pop(sequence, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    def _record(self, identity, generation, device, sequence, frame, states, received, mono):
        self._current(identity, generation, device)
        self.reports[identity] = {"states": states, "received": received, "monotonic": mono,
            "sequence": sequence, "digest": digest(frame), "generation": generation, "device": device}
        self.receiver.availability[identity] = {"state": "online", "checked_at": received.isoformat(),
            "source": "correlated_controller_query", "output_state": "Unknown"}

    async def execute(self, request, mark_sent):
        identity = request["device_id"]
        if identity == "1002851416":
            need(type(request.get("channel")) is int and request["channel"] == 1,
                 "command_channel_not_allowed")
        generation, device = self._bind(identity)
        expires = timestamp(request["expires_at"])
        remaining = (expires - self.receiver.state.utcnow()).total_seconds()
        need(remaining > 0, "command_request_expired")
        params = {"switches": [{"outlet": request["channel"]-1,
                                "switch": request["state"].lower()}]}
        async with asyncio.timeout(min(5, remaining)):
            command_sequence, ack, _, acknowledged, _ = await self._exchange(identity, generation, device,
                params, query=False, expires=expires, before_send=mark_sent)
            query_sequence, frame, states, received, mono = await self._exchange(identity, generation, device,
                None, query=True, expires=expires)
            need(command_sequence != query_sequence and received >= acknowledged
                 and states.get(request["channel"]) == request["state"], "sonoff_command_state_unconfirmed")
            self._record(identity, generation, device, query_sequence, frame, states, received, mono)
            return {"accepted": True, "status": "controller_accepted", "availability": "online",
                "transport": TRANSPORT, "responded_at": received.isoformat(), "response_digest": digest(frame),
                "provider_confirmation": {"version": "rootline_sonoff_cloud_confirmation.v1",
                    "device_id": identity, "channel": request["channel"], "state": request["state"],
                    "sonoff_entry_id": self.entry_id, "command_error": 0, "query_error": 0,
                    "command_sequence": command_sequence, "query_sequence": query_sequence,
                    "command_response_digest": digest(ack), "command_acknowledged_at": acknowledged.isoformat(),
                    "received_at": received.isoformat(), "observer_epoch": self.epoch,
                    "source": "authenticated_provider_query"}}

    async def query(self, identity):
        try:
            generation, device = self._bind(identity)
            expires = self.receiver.state.utcnow() + timedelta(seconds=5)
            async with asyncio.timeout(5):
                sequence, frame, states, received, mono = await self._exchange(identity, generation, device,
                    None, query=True, expires=expires)
            self._record(identity, generation, device, sequence, frame, states, received, mono)
            return "query_provider_reported"
        except asyncio.CancelledError:
            raise
        except Exception:
            self.reports.pop(identity, None)
            self.receiver.availability[identity] = {"state": "unknown", "checked_at": self.receiver.state.utcnow().isoformat(),
                "source": "correlated_controller_query", "output_state": "Unknown"}
            return "query_unproven"

    def snapshot(self, identity):
        now = self.receiver.state.utcnow()
        report = self.reports.get(identity)
        try:
            self._current(identity, report["generation"] if report else self.generation, report.get("device") if report else None)
            ready = True
        except Exception:
            ready = False
            report = None
        age = (now - report["received"]).total_seconds() if report else None
        elapsed = self._monotonic()-report["monotonic"] if report else None
        fresh = (ready and age is not None and elapsed is not None and math.isfinite(age) and math.isfinite(elapsed)
            and 0 <= age <= MAX_AGE and 0 <= elapsed <= MAX_AGE and abs(age-elapsed) <= 2)
        return {"contract_version": VERSION, "device_id": identity, "model": DEVICES[identity][0],
            "uiid": DEVICES[identity][1], "observer_epoch": self.epoch, "generated_at": now.isoformat(),
            "maximum_age_seconds": MAX_AGE, "source_authentication": "authenticated_ewelink_cloud",
            "transport": TRANSPORT, "sonoff_entry_id": self.entry_id, "control_commands": 0,
            "status": "Available" if fresh else "Unknown", "diagnostics": {},
            "command_capability": {"contract_version": "rootline_controller_command.v1", "available": ready,
                "transport": TRANSPORT, "physical_state_proof": False},
            "controller_availability": self.receiver.availability.get(identity, {"state": "unknown"}) if ready else {"state": "unknown"},
            "channels": [{"channel": channel, "state": report["states"].get(channel, "Unknown") if fresh else "Unknown",
                "fresh": bool(fresh and channel in report["states"]), "age_seconds": age,
                "received_at": report["received"].isoformat() if fresh else None,
                "source": "sonoff_cloud_query", "sequence": report["sequence"] if fresh else None,
                "sequence_kind": "correlated_provider_query", "report_digest": report["digest"] if fresh else None}
                for channel in range(1, DEVICES[identity][2] + 1)]}

    @staticmethod
    def _same(first, second):
        return (first is not None and second is not None and len(first) == len(second) == 5
            and all(a is b for a, b in zip(first[:4], second[:4])) and first[4] == second[4])

    def _monotonic(self):
        value = getattr(self.receiver.state, "monotonic", time.monotonic)()
        need(type(value) in (int, float) and math.isfinite(value), "sonoff_clock_invalid")
        return value
