"""Recovery reaches the real managed cycle/coordinators before optional planning.

Synthetic stores/transports deny every ON edge. The eager-ordering reference
inlines the current factory solely to demonstrate the report/recovery ordering
failure. It is not an assertion of byte-equivalence with an earlier release.
"""
import ast
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import partial
import inspect

import pytest

from modules.telemetry import rootline_execution_runtime as runtime
from modules.telemetry import rootline_managed_devices_runtime as managed
from modules.telemetry import rootline_water_energy_plan as plan_module
from modules.telemetry.rootline_irrigation_execution_store import RootlineExecutionStoreUnavailable

NOW = datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc)
FLAGS = ("ROOTLINE_FERTILIZER_MIXING_ENABLED", "ROOTLINE_FERTILIZER_INJECTION_ENABLED", "ROOTLINE_BOREHOLE_ENABLED")


@pytest.fixture(autouse=True)
def fresh_synthetic_power(monkeypatch):
    from modules.telemetry.rootline_owner_controls import project_owner_controls
    monkeypatch.setattr("modules.telemetry.rootline_owner_controls.load_runtime_owner_controls",
        lambda *_args, **kwargs: project_owner_controls([], now=kwargs.get("now") or NOW))
    # Keep backup eligible until the scenario introduces its intended stop duty.
    monkeypatch.setattr(plan_module,"read_current_borehole_faults",lambda *_,**__:True)
    monkeypatch.setattr("modules.telemetry.power_service.get_current_power_state",
        lambda **_: ({"success":True,"source":{"last_reading_at":NOW.isoformat()},
            "current":{"battery_soc_pct":90,"solar_power_w":1499,"load_power_w":1000,
                "grid_power_w":0,"battery_power_w":-499,"battery_state":"charging"}},200))


def predecessor_ast():
    node = ast.parse(inspect.getsource(runtime.run_rootline_managed_device_reassessment)).body[0]
    index = next(i for i, n in enumerate(node.body) if isinstance(n, ast.FunctionDef) and n.name == "build_evidence")
    factory = node.body[index]
    assert isinstance(factory.body[-1], ast.Return)
    body = deepcopy(factory.body[:-1])
    handler = body[0].handlers[0]
    failure_raise = next(statement for statement in handler.body
        if isinstance(statement, ast.Raise) and isinstance(statement.exc, ast.Call)
        and isinstance(statement.exc.func, ast.Name)
        and statement.exc.func.id == "ManagedDevicePlanningUnavailable")
    failure_result = failure_raise.exc.args[0]
    handler.body = [ast.Return(value=failure_result)]
    handler.name = None
    invocation = next(n.value for n in node.body if isinstance(n,ast.Assign)
        and isinstance(n.value,ast.Call) and isinstance(n.value.func,ast.Name)
        and n.value.func.id == "run_rootline_managed_device_cycle")
    call = ast.Return(value=deepcopy(invocation))
    assert isinstance(call, ast.Return)
    call.value.keywords = [kw for kw in call.value.keywords if kw.arg != "evidence_factory"]
    next(kw for kw in call.value.keywords if kw.arg == "evidence").value = ast.Name(id="packet", ctx=ast.Load())
    # The eager reference has no inventory phase: explicitly bind every
    # preparation identity formerly implicit in its inlined factory.
    pending = ast.parse("pending_devices = {'FERTILIZER-MIXER-CH2', 'FERTILIZER-INJECTION-CH1', 'BOREHOLE-1-MINI-R4-CH1'}").body
    node.body = node.body[:index] + pending + body + [call]
    for statement in node.body:
        if isinstance(statement, ast.ImportFrom) and statement.module == "modules.telemetry.rootline_managed_devices_runtime":
            statement.names = [name for name in statement.names if name.name != "ManagedDevicePlanningUnavailable"]
    return ast.fix_missing_locations(node)


def predecessor():
    namespace = dict(vars(runtime))
    exec(compile(ast.Module(body=[predecessor_ast()], type_ignores=[]), "<predecessor-reassessment>", "exec"), namespace)
    return namespace["run_rootline_managed_device_reassessment"]


def active(kind="mixer", *, due=True, claimed=False):
    row = {"execution_id": "synthetic-" + kind, "state": "claimed_recovery_required" if claimed else "Active",
        "primary_stop_deadline": (NOW + timedelta(seconds=-1 if due else 60)).isoformat(),
        "claimed_at": (NOW - timedelta(minutes=6)).isoformat(), "maximum_duration_seconds": 300,
        "on_attempts":1,
        "start_evidence": {"authoritative": True, "state": "ON",
            "retrieved_at":(NOW-timedelta(minutes=5)).isoformat()},
        "provider_start_evidence": {"authoritative": True, "state": "ON",
            "retrieved_at": (NOW-timedelta(minutes=5)).isoformat()}}
    if kind != "borehole":
        row.update({"auxiliary_device_id": "FERTILIZER-INJECTION-CH1" if kind == "injector" else "FERTILIZER-MIXER-CH2",
            "device_type": "fertilizer_injection_valve" if kind == "injector" else "fertilizer_mixer",
            "device_id": "100204d497", "channel": 1 if kind == "injector" else 2})
    return row


class Store:
    def __init__(self, kind=None, *, both=False, vanish=False, fail_action=None, failure=None):
        self.aux = active(kind) if kind and kind != "borehole" else None
        self.borehole = active("borehole") if kind == "borehole" or both else None
        self.vanish, self.fail_action, self.failure = vanish, fail_action, failure
        self.calls, self.writes, self.used = [], [], {}
        self.loads = Counter()

    def __call__(self, action, payload):
        self.calls.append(action)
        if action == self.fail_action:
            raise self.failure or RootlineExecutionStoreUnavailable(action)
        if action == "load_active_auxiliaries":
            self.loads[action] += 1
            return [deepcopy(self.aux)] if self.aux else []
        if action in {"load_active_auxiliary", "load_active_borehole"}:
            self.loads[action] += 1
            if self.vanish and (self.loads[action] > 1 or action == "load_active_auxiliary"):
                return None
            return deepcopy(self.aux if action.endswith("auxiliary") else self.borehole)
        if action in {"load_auxiliary_off_attempts", "load_borehole_off_attempts"}:
            return [{"attempt": n} for n in sorted(self.used.get(payload, set()))]
        if action == "load_auxiliary_physical_outcome":
            return None
        if action in {"dispatch_borehole_off_edge", "dispatch_auxiliary_off_edge"}:
            family = "borehole" if action == "dispatch_borehole_off_edge" else "auxiliary"
            slot = {key: payload[key] for key in ("execution_id", "attempt")}
            if not self("claim_" + family + "_off_attempt", slot)["created"]:
                return {"accepted_unambiguous": False, "provider_command_attempted": False}
            outcome = payload["dispatch"]()
            self("record_" + family + "_off_outcome", {**slot, "outcome": outcome})
            return {**outcome, "provider_command_attempted": True}
        if action == "record_borehole_aborted":
            return {"success": False, "provider_final_off_evidence": payload["read_final_off"]()}
        if action in {"claim_auxiliary_off_attempt", "claim_borehole_off_attempt"}:
            seen = self.used.setdefault(payload["execution_id"], set())
            created = payload["attempt"] not in seen
            seen.add(payload["attempt"])
            self.writes.append((action, deepcopy(payload)))
            return {"success": True, "created": created}
        if action in {"record_auxiliary_off_outcome", "record_borehole_off_outcome", "record_auxiliary_exception"}:
            self.writes.append((action, deepcopy(payload)))
            return {"success": True, "created": True}
        if action in {"record_auxiliary_completed", "record_auxiliary_control_pulse_stopped", "record_borehole_completed",
                      "contain_auxiliary_device", "contain_borehole"}:
            self.writes.append((action, deepcopy(payload)))
            if action == "record_borehole_completed":
                self.borehole = None
            elif action != "contain_borehole" and (action != "contain_auxiliary_device" or payload.get("shutdown_verified") is True):
                self.aux = None
            return {"success": True, "created": True}
        raise AssertionError("Unexpected store effect: " + action)


class OffOnlyTransport:
    def __init__(self, *, accepted=True, verified=True, raise_write=False, raise_read=False):
        self.accepted, self.verified = accepted, verified
        self.raise_write, self.raise_read = raise_write, raise_read
        self.commands, self.reads, self.safety_reads = [], [], []

    def set_state(self, **kwargs):
        assert kwargs["state"] == "OFF", "An ON edge is forbidden in this recovery fixture"
        if self.raise_write:
            raise RuntimeError("synthetic-provider-write-error")
        self.commands.append(deepcopy(kwargs))
        return {"accepted_unambiguous": self.accepted, "status": "accepted" if self.accepted else "ambiguous"}

    def read_output_state(self, **kwargs):
        self.reads.append(kwargs)
        if self.raise_read:
            raise RuntimeError("synthetic-provider-read-error")
        return {"authoritative": self.verified, "state": "OFF" if self.verified else "Unknown", "evidence_id": "synthetic-final-off", "retrieved_at":NOW.isoformat()}

    def read_safety_configuration(self, **kwargs):
        self.safety_reads.append(kwargs)
        return {}


class Evidence:
    def __init__(self, *, fail=False):
        self.calls = []
        self.fail = fail

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("optional-planner-unavailable")
        return {"synthetic_generation": len(self.calls)}, NOW.date().isoformat(), kwargs["now"]


def invoke(store, transport, loader, *, function=None, environ=None, now=NOW, clock=None):
    return (function or runtime.run_rootline_managed_device_reassessment)(
        environ={} if environ is None else environ, now=now, database_url="postgresql://synthetic-inert",
        store=store, token_store=object(), transport=transport, evidence_loader=loader,
        clock=clock or (lambda: now))


@pytest.mark.parametrize("read_delay_seconds", [0, 2])
@pytest.mark.parametrize("kind", [None, "mixer", "injector", "borehole"])
def test_healthy_predecessor_results_and_canonical_effects_match(
        kind, read_delay_seconds, record_property, monkeypatch):
    # Both ordering paths run the actual coordinators against the same elapsed
    # provider-read clock. Independent wall-clock instants cannot be compared
    # byte-for-byte now that completion correctly records time after readback.
    clock = [NOW]
    monkeypatch.setattr(managed, "advance_auxiliary_execution", partial(
        managed.advance_auxiliary_execution, clock=lambda: clock[0]))
    monkeypatch.setattr(managed, "advance_borehole_execution", partial(
        managed.advance_borehole_execution, clock=lambda: clock[0]))

    class TimedOffOnlyTransport(OffOnlyTransport):
        def read_output_state(self, **kwargs):
            result = super().read_output_state(**kwargs)
            clock[0] += timedelta(seconds=read_delay_seconds)
            return {**result, "retrieved_at": clock[0].isoformat()}

    old_store, new_store = Store(kind), Store(kind)
    old_transport, new_transport = TimedOffOnlyTransport(), TimedOffOnlyTransport()
    old_loader, new_loader = Evidence(), Evidence()
    flags = {FLAGS[0]: "true"} if kind is None else {}
    old = invoke(old_store, old_transport, old_loader, function=predecessor(),
        clock=lambda: clock[0], environ=flags)
    clock[0] = NOW
    new = invoke(new_store, new_transport, new_loader, clock=lambda: clock[0], environ=flags)
    assert new == old
    assert new_store.calls == (old_store.calls * 2 if kind is None else old_store.calls)
    assert new_store.writes == old_store.writes
    assert new_transport.commands == old_transport.commands
    assert len(old_loader.calls) == 1
    assert len(new_loader.calls) == (1 if kind is None else 0)
    if kind is not None:
        expected_completion = (NOW + timedelta(seconds=read_delay_seconds)).isoformat()
        completed = new["execution"]
        assert completed["completed_at"] == expected_completion
        shutdown = completed["provider_final_off_evidence" if kind == "borehole" else "shutdown_evidence"]
        assert shutdown["retrieved_at"] == expected_completion
        assert new_store.writes[-1][1]["completed_at"] == expected_completion
        assert [command["state"] for command in new_transport.commands] == ["OFF"]
        if kind != "borehole":
            assert completed["accounted_mixing_seconds"] == (300 if kind == "mixer" else 0)
            assert completed["physical_outcome_verified"] is False
    record_property("optional_planning_before", len(old_loader.calls))
    record_property("optional_planning_after", len(new_loader.calls))

@pytest.mark.parametrize("kind,status", [("mixer", "auxiliary_completed"), ("injector", "auxiliary_control_pulse_off_verified"), ("borehole", "borehole_completed")])
def test_failed_optional_planner_no_longer_prevents_due_recovery(kind, status):
    prior_store, prior_transport = Store(kind), OffOnlyTransport()
    old = invoke(prior_store, prior_transport, Evidence(fail=True), function=predecessor())
    assert old["status"] == "managed_device_evidence_unavailable"
    assert prior_store.calls == prior_transport.commands == []
    store, transport, loader = Store(kind), OffOnlyTransport(), Evidence(fail=True)
    result = invoke(store, transport, loader, environ={FLAGS[0]: "true"})
    outcomes=result.get("outcomes") or [result]
    assert outcomes[0]["status"] == status and result["blocks_bc"] is False
    assert result["managed_device_recovery"] is True
    assert len(loader.calls) == (0 if kind == "mixer" else 1)
    if kind != "mixer":
        assert outcomes[1]["status"] == "managed_device_evidence_unavailable"
    assert [c["state"] for c in transport.commands] == ["OFF"]
    assert all(not action.endswith("before_on") for action in store.calls)


@pytest.mark.parametrize("kind", ["mixer", "borehole"])
def test_active_not_due_skips_planning_without_extra_active_reads(kind):
    store = Store(kind)
    if kind == "mixer": store.aux = active(kind, due=False)
    else: store.borehole = active(kind, due=False)
    transport, loader = OffOnlyTransport(), Evidence(fail=True)
    result = invoke(store, transport, loader)
    assert result["status"] == ("auxiliary_active" if kind == "mixer" else "borehole_completed")
    assert transport.commands == loader.calls == []
    assert store.loads == ({"load_active_auxiliaries": 1, "load_active_auxiliary": 1, "load_active_borehole": 1} if kind == "mixer" else {
        "load_active_auxiliaries": 1, "load_active_borehole": 2})


def test_each_existing_active_duty_receives_supervision_before_optional_reports():
    store, transport, loader = Store("mixer", both=True), OffOnlyTransport(), Evidence(fail=True)
    result = invoke(store, transport, loader)
    assert result["status"] == "managed_devices_advanced" and store.borehole is None
    assert {c["device_id"] for c in transport.commands} == {"100204d497", "1002851416"}
    assert store.loads["load_active_borehole"] == 2 and loader.calls == []


@pytest.mark.parametrize("kind", ["mixer", "borehole"])
def test_active_disappearing_on_coordinator_reload_never_mints_new_on(kind):
    store, transport, loader = Store(kind, vanish=True), OffOnlyTransport(), Evidence(fail=True)
    result = invoke(store, transport, loader)
    assert result["status"] == ("auxiliary_recovery_already_terminal" if kind == "mixer" else "borehole_eligibility_invalid")
    assert result["blocks_bc"] is False and transport.commands == loader.calls == store.writes == []


@pytest.mark.parametrize("kind", ["mixer", "borehole"])
def test_ambiguous_off_uses_existing_three_attempt_budget_and_replay_containment(kind):
    store, transport, loader = Store(kind), OffOnlyTransport(accepted=False, verified=False), Evidence(fail=True)
    first = invoke(store, transport, loader)
    second = invoke(store, transport, loader)
    expected = "auxiliary_shutdown_intervention_required" if kind == "mixer" else "borehole_shutdown_unverified"
    assert first["status"] == second["status"] == expected
    assert first["hardware_commands"] == 3 and second["hardware_commands"] == 0
    assert len(transport.commands) == 3 and len({c["idempotency_key"] for c in transport.commands}) == 3
    assert first["blocks_bc"] is second["blocks_bc"] is False and loader.calls == []
    assert not any(action in {"record_auxiliary_completed", "record_borehole_completed"} for action, _ in store.writes)


@pytest.mark.parametrize("kind", ["mixer", "borehole"])
def test_ambiguous_command_with_authoritative_off_keeps_existing_completion(kind):
    store, transport, loader = Store(kind), OffOnlyTransport(accepted=False, verified=True), Evidence(fail=True)
    result = invoke(store, transport, loader)
    assert result["status"] == ("auxiliary_completed" if kind == "mixer" else "borehole_completed")
    assert result["hardware_commands"] == 3 and len(transport.reads) == 1 and loader.calls == []


@pytest.mark.parametrize("kind", ["mixer", "borehole"])
def test_readback_failure_remains_unknown_and_never_records_completion(kind):
    store, transport = Store(kind), OffOnlyTransport(raise_read=True)
    result = invoke(store, transport, Evidence(fail=True))
    assert result["status"] in {"auxiliary_shutdown_intervention_required", "borehole_shutdown_unverified"}
    assert not any(action in {"record_auxiliary_completed", "record_borehole_completed"} for action, _ in store.writes)


@pytest.mark.parametrize("action", ["load_active_auxiliaries", "load_active_borehole"])
def test_unavailable_canonical_store_holds_before_optional_planner(action):
    store, loader, transport = Store(fail_action=action), Evidence(fail=True), OffOnlyTransport()
    result = invoke(store, transport, loader)
    assert result["status"] == ("auxiliary_inventory_unproven" if action == "load_active_auxiliaries" else "borehole_inventory_unproven")
    assert result["blocks_bc"] is (action == "load_active_auxiliaries")
    assert loader.calls == transport.commands == []


@pytest.mark.parametrize("failure", [RuntimeError("canonical-read-error"), managed.ManagedDevicePlanningUnavailable({"status": "must-propagate"})])
def test_recovery_errors_are_not_relabeled_as_optional_planning_failure(failure):
    store = Store("mixer", fail_action="load_auxiliary_off_attempts", failure=failure)
    result=invoke(store, OffOnlyTransport(), Evidence())
    assert result["status"] == "auxiliary_supervision_unproven"
    assert result["success"] is False and result["effects_unknown"] is True


def test_provider_write_exception_keeps_existing_propagation():
    result=invoke(Store("mixer"), OffOnlyTransport(raise_write=True), Evidence(fail=True))
    assert result["status"] == "auxiliary_supervision_unproven"
    assert result["success"] is False and result["effects_unknown"] is True


@pytest.mark.parametrize("stage", ["load", "refresh", "build"])
def test_idle_original_planning_error_result_is_preserved(monkeypatch, stage):
    loader = Evidence(fail=stage == "load")
    fault_calls = []
    def fail(*_args, **_kwargs):
        fault_calls.append(stage)
        raise RuntimeError("planning-boundary-error")
    if stage == "refresh": monkeypatch.setattr(runtime, "_refresh_active_irrigation_readback", fail)
    if stage == "build": monkeypatch.setattr(runtime, "project_saved_program_for_execution", fail)
    flags = {FLAGS[0]: "true"}
    old = invoke(Store(), OffOnlyTransport(), loader, function=predecessor(), environ=flags)
    new = invoke(Store(), OffOnlyTransport(), Evidence(fail=stage == "load"), environ=flags)
    assert new == old == {**runtime._safe("managed_device_evidence_unavailable"), "blocks_bc": False}
    if stage in {"refresh", "build"}:
        assert fault_calls == [stage, stage]  # both implementations reached the injected fault



def test_legacy_unknown_mixer_duration_is_held_without_fabricated_budget():
    def bad_packet(**kwargs):
        return {"fertilizer_executions": [{"device_type": "fertilizer_mixer", "completed_at": NOW.isoformat(),
                  "verified_runtime_minutes": "not-a-number"}]}, NOW.date().isoformat(), kwargs["now"]
    for fn in (predecessor(), runtime.run_rootline_managed_device_reassessment):
        transport=OffOnlyTransport()
        result=invoke(Store(),transport,bad_packet,function=fn,environ={FLAGS[0]: "true"})
        assert result["status"]=="no_eligible_managed_device_task" and transport.commands==[]


@pytest.mark.parametrize("flag", FLAGS)
def test_idle_enabled_and_reenabled_calls_use_fresh_planning_once_each(monkeypatch, flag):
    loader, transport, store = Evidence(), OffOnlyTransport(), Store()
    observed = []
    original = runtime.project_saved_program_for_execution
    def build(saved, evidence, *args, **kwargs):
        observed.append(evidence["synthetic_generation"])
        return original(saved, evidence, *args, **kwargs)
    monkeypatch.setattr(runtime, "project_saved_program_for_execution", build)
    for value in ("true", "false", " TRUE "):
        result = invoke(store, transport, loader, environ={flag: value})
        assert result["status"] == "no_eligible_managed_device_task"
    # Disabled starts still permit evidence for an existing final flush.
    assert observed == [1, 2, 3] and len(loader.calls) == 3 and transport.commands == []
    assert store.loads == {"load_active_auxiliaries": 6, "load_active_borehole": 6}


def test_dictionary_cycle_api_remains_valid_without_a_factory():
    store, transport = Store(), OffOnlyTransport()
    result = managed.run_rootline_managed_device_cycle(evidence={}, transport=transport,
        environ={}, store=store, now=NOW)
    assert result["status"] == "no_eligible_managed_device_task" and transport.commands == []


class HistoryConnection:
    def __init__(self, calls): self.calls = calls
    def __enter__(self): return self
    def __exit__(self, *_args): return False
    def cursor(self): return self
    def execute(self, query, _params=None):
        parent_actions = bool(_params and isinstance(_params[0], list)
                              and "record_job_resolution" in _params[0])
        label = ("outcomes" if "rootline_operational_intake" in query else
                 "credits" if "credit_json" in query else
                 "clock" if "clock_timestamp" in query else
                 "irrigation_events" if "from public.irrigation_events" in query else
                 "parent_execution_history" if parent_actions else "executions")
        self.calls.append(label)
    def fetchall(self): return []
    def fetchone(self): return (NOW,)


def test_actual_scheduled_gateway_keeps_first_specialist_history_read_but_skips_second(monkeypatch, record_property):
    from modules.oom_sakkie.telegram_gateway import handle_rootline_reassessment_trigger
    from modules.oom_sakkie.automatic_reassessment_scheduler import SCHEDULER_IDENTITY
    from modules.oom_sakkie import bounded_postgres_read
    from modules.telemetry.rootline_irrigation_history import read_canonical_irrigation_history
    monkeypatch.setattr("modules.oom_sakkie.documents_green_followup_runtime.recover_documents_green_physical_follow_up", lambda **_: {"handled": False})
    monkeypatch.setattr("modules.oom_sakkie.rootline_protected_mixer.reassess_due_mixer_presence", lambda **_: {"status": "no_reassessable_mixer_presence"})
    monkeypatch.setattr("modules.oom_sakkie.farm_manager_runtime._load_herdmaster", lambda *_a, **_k: {})
    monkeypatch.setattr("modules.pig_weights.farm_supabase_read_service.get_breeding_attention_source_snapshot", lambda **_: {"success": True, "read_progress": {"status": "complete"}, "allocation_inputs": {"litter_rows": []}, "mating_rows": [], "observation_rows": []})
    monkeypatch.setattr("modules.sales.sales_transaction_read.list_sales_transactions", lambda: ({"success": True, "sales_transactions": []}, 200))
    monkeypatch.setattr("modules.oom_sakkie.daily_farm_manager.run_daily_farm_manager", lambda **_: {"status": "synthetic_quiet", "telegram_sends": 0})
    counts = []
    for fn in (predecessor(), runtime.run_rootline_managed_device_reassessment):
        reads, specialist_calls, optional_calls = [], [], []
        monkeypatch.setattr(bounded_postgres_read, "connect_bounded_read", lambda **_: HistoryConnection(reads))
        def history_projection():
            value = read_canonical_irrigation_history(connect=lambda: HistoryConnection(reads), now=NOW)
            assert value["status"] == "Available"
            return value
        def optional(**kwargs):
            optional_calls.append(1)
            evidence = plan_module._read_managed_device_evidence("synthetic", NOW)
            history_projection()
            return evidence, NOW.date().isoformat(), NOW
        def specialist():
            from tests.test_oom_sakkie_rootline_reassessment_delivery import complete_plan_fixture
            specialist_calls.append(1)
            plan_module._read_managed_device_evidence("synthetic", NOW)
            history_projection()
            return complete_plan_fixture({"success": True, "overall_status": "Hold", "operating_date": NOW.date().isoformat(),
                "result_id": "synthetic-result", "generation": "synthetic-generation",
                "evidence_cutoff": (NOW - timedelta(seconds=1)).isoformat(),
                "recommendations": [], "owner_brief": {"family_fact_needed": ""}})
        schedules, lifecycle = {}, {}
        def schedule(action, identity, payload):
            if action == "load_latest_outcome": return None
            if action == "load_schedule": return schedules.get(identity + "-OUTCOME") or schedules.get(identity)
            key = identity if action == "claim_schedule" else identity + "-OUTCOME"
            created = key not in schedules; schedules.setdefault(key, dict(payload))
            return {"success": True, "created": created}
        def state(action, identity, payload):
            if action == "load_unresolved":
                return {"contract_version":"rootline_operating_day_delivery_inventory.v1", "scope":{"kind":"operating_day","operating_date":payload["operating_date"],"complete":True}, "global_history":{"complete":True}, "historical_unresolved_identities":[], "historical_identity_proofs":{}, "complete": True, "packets": [row for row in lifecycle.values()
                    if row.get("delivery_state") in {"pending", "ambiguous"}
                    and f'{row["owner_user_id"]}|{row["chat_id"]}' == identity]}
            if action == "load_delivered": return None
            if action == "load_identity": return lifecycle.get(identity)
            if action in {"record_observation", "claim_pending"}:
                created = identity not in lifecycle; lifecycle.setdefault(identity, payload)
                return {"success": True, "created": created}
            if action == "mark_delivered":
                lifecycle[identity] = {**lifecycle[identity], **payload}; return {"success": True}
            return None
        store, transport = Store("mixer"), OffOnlyTransport()
        env = {"OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED": "true", "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN": "x" * 40,
               "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS": "42", FLAGS[0]: "true"}
        payload = {"scheduler_identity": SCHEDULER_IDENTITY, "specialist": "ROOTLINE", "due_at": NOW.isoformat(),
            "evidence_cutoff": (NOW - timedelta(seconds=1)).isoformat(), "owner_user_id": "42", "chat_id": "42",
            "trigger": "declared_time", "trigger_id": "synthetic-schedule", "trigger_timestamp": NOW.isoformat()}
        result, status = handle_rootline_reassessment_trigger(payload,
            {"X-Oom-Sakkie-Telegram-Token": "x" * 40}, env, scheduler_now=NOW,
            specialist_loader=specialist, schedule_store=schedule, state_store=state,
            active_supervision_cycle=lambda **kwargs: runtime.supervise_rootline_active_execution(
                store=lambda *args: None, **kwargs),
            daily_plan_generator=lambda _: {"success": True, "status": "daily_plan_created", "readback_bound": True,
                "daily_plan": {"daily_plan_id": "synthetic-plan", "operating_date": NOW.date().isoformat(), "generation": 1, "evidence_sha256": "a" * 64}},
            family_delivery=lambda *_a, **_k: {"success": True, "status": "family_message_delivered", "telegram_message_id": "synthetic-message", "telegram_sends": 1},
            managed_device_cycle=lambda **kwargs: invoke(store, transport, optional, function=fn,
                environ=kwargs["environ"], now=kwargs["now"]))
        assert status == 200 and result["execution_status"] == "auxiliary_completed"
        assert len(specialist_calls) == 1 and [c["state"] for c in transport.commands] == ["OFF"]
        counts.append((len(optional_calls), Counter(reads)))
    labels = ("executions", "outcomes", "credits", "clock", "irrigation_events", "parent_execution_history")
    assert counts == [(1, {label: 2 for label in labels}), (0, {label: 1 for label in labels})]
    record_property("first_specialist_managed_selects_retained", 2)
    record_property("first_specialist_parent_execution_select_retained", 1)
    record_property("duplicate_optional_managed_selects_removed", 2)
    record_property("duplicate_optional_parent_execution_select_removed", 1)
    record_property("synthetic_boundary_only_not_live_savings", True)


@pytest.mark.parametrize("kind", ["mixer", "borehole", "both"])
def test_activity_appearing_during_planning_is_recovered_before_any_new_start(kind):
    store, transport, calls = Store(), OffOnlyTransport(), []
    def load(**kwargs):
        calls.append(1)
        if kind in {"mixer", "both"}: store.aux = active("mixer")
        if kind in {"borehole", "both"}: store.borehole = active("borehole")
        return {}, NOW.date().isoformat(), kwargs["now"]
    result = invoke(store, transport, load, environ={flag: "true" for flag in FLAGS})
    assert result["status"] == ({"borehole":"borehole_completed", "both":"managed_devices_advanced"}.get(kind, "auxiliary_completed"))
    assert result["managed_device_recovery"] is True and len(calls) == 1
    assert [c["state"] for c in transport.commands] == ["OFF"] * (2 if kind == "both" else 1)
    assert not any(action.endswith("before_on") for action in store.calls)
    if kind == "both": assert store.borehole is None


@pytest.mark.parametrize("action", ["load_active_auxiliaries", "load_active_borehole"])
def test_post_planning_store_unavailable_holds_before_any_start(action):
    store, transport, calls = Store(), OffOnlyTransport(), []
    def load(**kwargs):
        calls.append(1); store.fail_action = action
        return {}, NOW.date().isoformat(), kwargs["now"]
    result = invoke(store, transport, load, environ={flag: "true" for flag in FLAGS})
    assert result["status"] == ("auxiliary_inventory_unproven" if action == "load_active_auxiliaries" else "borehole_inventory_unproven")
    assert result["blocks_bc"] is (action == "load_active_auxiliaries")
    assert calls == [1] and transport.commands == store.writes == []
