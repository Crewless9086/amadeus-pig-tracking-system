"""Offline real gateway -> managed -> coordinator admission/stop ordering."""
from copy import deepcopy
from datetime import timedelta

import psycopg
import pytest

from modules.telemetry import rootline_managed_devices_runtime as managed
from modules.telemetry.rootline_command_acceptance import MODE
from modules.telemetry.rootline_irrigation_execution_store import RootlineExecutionStoreUnavailable
from tests.test_rootline_active_supervision import (
    ENV as GATEWAY_ENV, NOW, ScheduleStore, gateway, reports,
)
from tests.test_rootline_command_mode import ENV, Store, Transport, receipt


class MixerDuty:
    def __init__(self, *, remaining=40, failure=psycopg.errors.QueryCanceled,
                 repeat_failure=False, reject_off=False):
        self.now = NOW
        self.trace = []
        self.waits = []
        self.reads = 0
        self.failure = failure
        self.repeat_failure = repeat_failure
        self.admissions = []
        self.safety_results = []
        self.schedules = ScheduleStore()
        self.env = {**GATEWAY_ENV, **ENV}
        claimed = NOW-timedelta(seconds=600-remaining)
        self.original = {
            "execution_id": "SYNTHETIC-MIXER-DEADLINE", "acceptance_mode": MODE,
            "device_id": "100204d497", "channel": 2, "stop_mode": "scheduled",
            "device_type": "fertilizer_mixer", "auxiliary_device_id": "FERTILIZER-MIXER-CH2",
            "claimed_at": claimed.isoformat(), "primary_stop_deadline": (claimed+timedelta(seconds=600)).isoformat(),
            "maximum_duration_seconds": 600, "state": "Active", "on_attempts": 1,
        }
        self.original["command_on_receipt"] = receipt(self.original, "ON", at=claimed+timedelta(seconds=26))
        rig = self

        class DutyStore(Store):
            def __call__(self, action, body):
                rig.trace.append(action)
                if action == "load_active_auxiliaries":
                    return deepcopy(list(self.auxiliary.values()))
                if action == "load_active_auxiliary":
                    rig.reads += 1
                    # First normal active-duty check succeeds. The existing
                    # near-deadline helper's fresh read then fails, as recorded
                    # in the genuine cycle. This is an offline injected fault.
                    if rig.failure and (rig.reads == 2 or rig.repeat_failure and rig.reads >= 2):
                        rig.now = max(rig.now, NOW+timedelta(seconds=remaining+1))
                        rig.trace.append("deadline_read_failed")
                        raise rig.failure("synthetic near-deadline canonical read cancellation")
                return super().__call__(action, body)

        class DutyTransport(Transport):
            def set_state(self, **kwargs):
                rig.trace.append("command_"+kwargs["state"])
                return super().set_state(**kwargs)

        self.store = DutyStore()
        self.store.auxiliary[self.original["auxiliary_device_id"]] = deepcopy(self.original)
        self.store.rows.append({**deepcopy(self.original), "action": "mark_auxiliary_active"})
        self.transport = DutyTransport(self.store, lambda: self.now)
        self.transport.reject_off = reject_off

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += timedelta(seconds=seconds)

    def managed_cycle(self, **kwargs):
        actual_callback = kwargs.get("after_safety")
        def callback(result):
            self.trace.append("admission_checkpoint")
            self.safety_results.append(deepcopy(result))
            return actual_callback(result) if actual_callback else None
        return managed.run_rootline_managed_device_cycle(
            evidence={}, store=self.store, transport=self.transport, environ=self.env,
            now=self.now, clock=lambda: self.now, deadline_wait=self.wait,
            after_safety=callback if actual_callback else None,
            refresh_after_safety=kwargs.get("refresh_after_safety", True),
            allow_new_starts=False, allow_borehole_starts=False,
        )

    def admission(self, **kwargs):
        self.trace.append("new_irrigation_admission")
        self.admissions.append(self.now)
        # Match the observed order/cost without issuing any hardware command.
        self.now += timedelta(seconds=82.448)
        return {"success": True, "status": "not_eligible", "hardware_commands": 0,
                "writes_farm_data": False}

    def cycle(self):
        return gateway(self.store, self.transport, schedules=self.schedules,
            source_env=self.env, supervision_clock=lambda: self.now,
            managed_device_cycle=self.managed_cycle, execution_cycle=self.admission,
            equipment_notification_cycle=lambda **_: {"success": True},
        )[0]


@pytest.mark.parametrize("failure", [psycopg.errors.QueryCanceled, RootlineExecutionStoreUnavailable])
def test_failed_mixer_deadline_blocks_actual_gateway_admission_but_refresh_still_stops(reports, failure):
    rig = MixerDuty(failure=failure)
    result = rig.cycle()
    assert rig.admissions == []
    first = rig.safety_results[0]
    assert first["status"] == "injector_deadline_supervision_unproven"
    assert first["blocks_bc"] is True and first["success"] is False
    assert first["effects_unknown"] is True
    assert rig.trace.index("deadline_read_failed") < rig.trace.index("admission_checkpoint") < rig.trace.index("command_OFF")
    assert len(rig.transport.calls) == 1 and rig.transport.calls[0][2] == "OFF"
    terminal = next(row for row in rig.store.rows if row["action"] == "record_auxiliary_completed")
    for key in ("execution_id", "claimed_at", "primary_stop_deadline", "maximum_duration_seconds", "command_on_receipt"):
        assert terminal[key] == rig.original[key]
    assert rig.store.auxiliary == {}
    assert result["effects_unknown"] is True and result["success"] is False
    durable = rig.schedules.rows[result["schedule_identity"]+":outcome"]
    assert durable["provider_effects_unknown"] is True and durable["hardware_commands"] == 1
    rig.cycle()  # Replay cannot admit or repeat the already committed OFF edge.
    assert rig.admissions == [] and len(rig.transport.calls) == 1


def test_repeated_canonical_failure_keeps_hold_without_new_command_or_added_retry(reports):
    rig = MixerDuty(repeat_failure=True)
    result = rig.cycle()
    assert rig.admissions == [] and rig.transport.calls == []
    assert rig.reads == 3  # Existing initial pass, deadline read, mandatory refresh only.
    assert rig.store.auxiliary and result["effects_unknown"] is True
    assert result["success"] is False


def test_unaccepted_off_keeps_existing_shutdown_uncertainty_and_blocks_admission(reports):
    rig = MixerDuty(reject_off=True)
    result = rig.cycle()
    # Existing controller shutdown already allows these three bounded slots.
    assert rig.admissions == [] and len(rig.transport.calls) == 3
    assert [call[3] for call in rig.transport.calls] == [
        rig.original["execution_id"]+f":OFF:{attempt}" for attempt in (1, 2, 3)]
    assert all(call[2] == "OFF" for call in rig.transport.calls)
    assert rig.store.auxiliary and result["effects_unknown"] is True
    assert not any(row["action"] == "record_auxiliary_completed" for row in rig.store.rows)


def test_normal_independent_mixer_does_not_block_new_camp_admission(reports):
    rig = MixerDuty(remaining=400, failure=None)
    rig.cycle()
    assert len(rig.admissions) == 1 and rig.transport.calls == []
    assert rig.safety_results[0]["success"] is True
    assert rig.safety_results[0]["blocks_bc"] is False
    assert rig.store.auxiliary[rig.original["auxiliary_device_id"]]["primary_stop_deadline"] == rig.original["primary_stop_deadline"]


def test_successful_near_deadline_mixer_stops_before_new_camp_admission(reports):
    rig = MixerDuty(failure=None)
    rig.cycle()
    assert rig.trace.index("command_OFF") < rig.trace.index("new_irrigation_admission")
    assert len(rig.admissions) == len(rig.transport.calls) == 1
    assert rig.safety_results[0]["blocks_bc"] is False
    assert rig.safety_results[0]["success"] is True
    assert rig.waits == [40.0]


@pytest.mark.parametrize("identity", ["FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"])
def test_existing_auxiliary_safety_exception_blocks_callback_and_preserves_unknown(identity):
    from tests.test_rootline_active_supervision import ExecutionStore, Transport as PhysicalTransport
    store = ExecutionStore()
    store.auxiliary = {"execution_id": "SYNTHETIC-OWNED-FAILURE", "state": "Active",
        "auxiliary_device_id": identity, "device_type": "fertilizer_mixer" if identity.endswith("CH2") else "fertilizer_injection_valve",
        "device_id": "100204d497", "channel": 2 if identity.endswith("CH2") else 1,
        "maximum_duration_seconds": 600, "claimed_at": (NOW-timedelta(seconds=601)).isoformat(),
        "primary_stop_deadline": (NOW-timedelta(seconds=1)).isoformat(), "on_attempts": 1}
    class FailedTransport(PhysicalTransport):
        def set_state(self, **kwargs):
            self.calls.append(kwargs)
            raise TimeoutError("synthetic existing safety command uncertainty")
    transport = FailedTransport()
    checkpoints = []
    result = managed.run_rootline_managed_device_cycle(evidence={}, store=store,
        transport=transport, clock=lambda: NOW, environ={}, allow_new_starts=False,
        allow_borehole_starts=False, after_safety=lambda value: checkpoints.append(deepcopy(value)))
    assert checkpoints[0]["blocks_bc"] is True
    assert checkpoints[0]["effects_unknown"] is True and checkpoints[0]["success"] is False
    assert result["effects_unknown"] is True and len(transport.calls) == 1
