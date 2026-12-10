"""Existing-scheduler composition for one canonical B/C execution artifact."""
from __future__ import annotations
from modules.telemetry.rootline_timed_control import (timed_control_enabled, timed_control_scope,
    timed_control_call, scheduled_execution, canonical_timed_authority)

from datetime import datetime, timedelta, timezone
import hashlib
import math
import os
from contextvars import ContextVar
from contextlib import nullcontext

from modules.telemetry.rootline_execution_authority import build_execution_eligibility
from modules.telemetry.rootline_ewelink_commissioned_baseline import (
    commissioned_controller_baseline, commissioned_registered_device_baseline,
)
from modules.telemetry.rootline_device_registry import (
    commissioned_irrigation_contract, commissioned_irrigation_contracts, rootline_device_registry, IRRIGATION_ZONE_IDS,
)
from modules.telemetry.rootline_ewelink_oauth_store import PostgresOAuthTokenStore
from modules.telemetry.rootline_ewelink_readback import read_current_device
from modules.telemetry.rootline_ifttt_transport import RootlineIFTTTTransport
from modules.telemetry.rootline_irrigation_coordinator import advance_irrigation_execution, _digest
from modules.telemetry.rootline_irrigation_execution_store import (
    RootlineExecutionStoreUnavailable, rootline_irrigation_execution_store,
    _bind_eligibility_reader, _release_eligibility_reader,
    _eligibility_reader_call, _bounded_eligibility_reads,
)
from modules.telemetry.rootline_water_energy_plan import (
    ZA_TZ, build_water_energy_plan, read_current_water_energy_evidence,
    project_saved_program_for_execution,
)


_NATIVE_EXECUTION_STORE = rootline_irrigation_execution_store
_NATIVE_CONTROLLER_READBACK = read_current_device


def _attach_controller_availability(transport, store, database_url, clock):
    if store is not _NATIVE_EXECUTION_STORE or not isinstance(transport, RootlineIFTTTTransport):
        return
    def record(identity, observation):
        if not isinstance(observation, dict) or not observation.get("checked_at"):
            return
        try:
            from modules.telemetry.rootline_controller_availability import reconcile_controller_availability
            reconcile_controller_availability(identity, observation, now=_aware(clock()), database_url=database_url)
        except Exception:
            # Visibility persistence cannot steal an outstanding OFF deadline.
            return
    transport.availability_recorder = record


def _refresh_one_controller_availability(transport, store, database_url, clock):
    """One optional read on the existing cycle, after owned duties and planning."""
    if store is not _NATIVE_EXECUTION_STORE or not isinstance(transport, RootlineIFTTTTransport):
        return
    from modules.telemetry.rootline_home_assistant import selected
    if not selected(transport.environ):
        return
    from modules.telemetry.rootline_owned_deadlines import check_owned_deadline
    check_owned_deadline()
    try:
        from modules.telemetry.rootline_cycle_budget import remaining_seconds
        if remaining_seconds(15) < 15:
            return
        from modules.telemetry.rootline_controller_availability import read_controller_availability
        from modules.telemetry.rootline_command_acceptance import moment
        now = _aware(clock())
        known = read_controller_availability(now=now, database_url=database_url)
        candidates = []
        for identity in ("100204e9bc", "100204d497", "1002851416"):
            checked = moment((known.get(identity) or {}).get("checked_at"))
            if checked is None or now-checked >= timedelta(seconds=60):
                candidates.append((checked or datetime.min.replace(tzinfo=timezone.utc), identity))
        if candidates:
            identity = min(candidates)[1]
            transport.read_controller_connection(device_id=identity)
    except Exception:
        pass
    check_owned_deadline()
_NATIVE_BC_METHODS = {name: getattr(RootlineIFTTTTransport, name) for name in (
    "read_safety_configuration", "final_bc_check", "_safety_from_snapshot",
    "_validated_snapshot", "_binding", "_channel", "_snapshot")}


@timed_control_call
def supervise_rootline_owned_injector(*, environ=None, store=rootline_irrigation_execution_store,
        transport=None, clock=None, deadline_wait=None):
    """Use the existing transport and execution rail for the earliest short duty."""
    source = os.environ if environ is None else environ
    if transport is None:
        transport = RootlineIFTTTTransport(token_store=PostgresOAuthTokenStore(
            str(source.get("DATABASE_URL") or "").strip()), environ=source)
    from modules.telemetry.rootline_managed_devices_runtime import supervise_owned_injector
    return supervise_owned_injector(store=store, transport=transport, clock=clock,
        deadline_wait=deadline_wait)


def _read_borehole_facts(readers, *, connect):
    """One pass owns a read-only connection; values never survive this call.

    Keep sequential SELECTs and READ COMMITTED visibility. A failed query
    discards its transaction before the next independent fact is attempted.
    """
    values, failed = {}, []
    manager = connection = None
    def close(error=None):
        nonlocal manager, connection
        owned, handle = manager, connection
        manager = connection = None
        if owned is not None:
            try:
                if handle is not None:
                    owned.__exit__(type(error) if error is not None else None,
                        error, error.__traceback__ if error is not None else None)
            finally:
                target = handle if handle is not None else owned
                if callable(getattr(target, "close", None)):
                    target.close()
    try:
        for name, reader in readers:
            try:
                if connection is None:
                    manager = connect()
                    connection = manager.__enter__()
                    row = connection.execute("select current_setting('transaction_isolation'),"
                        "current_setting('transaction_read_only')").fetchone()
                    if row != ("read committed", "on"):
                        raise RuntimeError("borehole_fact_transaction_unproven")
                values[name] = reader(connection)
            except Exception as exc:
                from modules.telemetry.rootline_cycle_budget import RootlineCycleDeadlineExceeded
                if isinstance(exc, RootlineCycleDeadlineExceeded):
                    raise
                failed.append(name)
                values[name] = None
                close(exc)
    except BaseException as exc:
        close(exc)
        raise
    finally:
        close()
    return {"values": values, "failed": failed}


@timed_control_call
def run_rootline_managed_device_reassessment(*, environ=None, now=None,
        database_url=None, store=rootline_irrigation_execution_store,
        token_store=None, transport=None,
        evidence_loader=read_current_water_energy_evidence, allow_new_starts=True,
        allow_borehole_starts=None, clock=None, after_safety=None, refresh_after_safety=True,
        stage_timings=None, defer_controller_connectivity=None, allow_eskom_off=False):
    """Supervise owned devices and advance independently eligible managed tasks.

    This composes existing planners, canonical device records and coordinators.
    Missing fertilizer-batch, active-irrigation, water-need or interlock evidence
    produces a no-command result local to the managed device.
    """
    source = environ if environ is not None else os.environ
    clock = clock or (lambda: datetime.now(timezone.utc))
    now = _aware(now or clock())
    database_url = str(database_url or source.get("DATABASE_URL") or "").strip()
    token_store = token_store or PostgresOAuthTokenStore(database_url)
    transport = transport or RootlineIFTTTTransport(
        token_store=token_store, environ=source)
    _attach_controller_availability(transport, store, database_url, clock)
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_borehole_commissioning import (
        build_borehole_runtime_eligibility, load_registered_borehole_baseline,
    )
    from modules.telemetry.rootline_managed_devices_runtime import (
        ManagedDevicePlanningUnavailable, run_rootline_managed_device_cycle,
    )
    from modules.telemetry.rootline_energy_policy import managed_energy_decision
    from modules.telemetry.rootline_owner_controls import load_runtime_owner_controls, energy_policy_digest
    power_cache = {}
    def current_energy(*, _connection=None):
        from modules.telemetry.power_service import get_current_power_state
        from modules.telemetry.rootline_water_energy_plan import _normalize_power
        if "value" not in power_cache:
            packet, status = get_current_power_state(database_url=database_url)
            power_cache["value"] = _normalize_power(packet) if status < 400 else {}
        decision_at = _aware(clock())
        power_cache["owner_controls"] = load_runtime_owner_controls(database_url, now=decision_at,
            **({"_connection": _connection} if _connection is not None else {}))
        return managed_energy_decision(power_cache["value"], now=decision_at,
            owner_controls=power_cache["owner_controls"])
    def connect_factory():
        return connect_bounded_rootline_postgres(
            database_url=database_url, read_only=True)
    def current_borehole_safety(*, _connection=None):
        from modules.telemetry.rootline_water_energy_plan import read_current_borehole_faults
        return read_current_borehole_faults(database_url, now=_aware(clock()),
            clock=clock, include_evidence=True,
            **({"_connection": _connection} if _connection is not None else {}))
    def borehole_energy(power, decision_at, *, continuous):
        owner_controls = load_runtime_owner_controls(database_url, now=decision_at)
        decision = managed_energy_decision(power, now=decision_at,
            owner_controls=owner_controls)
        if not continuous:
            return {"eligible": decision["borehole_eligible"]}
        return {**decision["borehole_energy_context"], "eligible": decision["continuous_borehole_eligible"],
            "owner_energy_policy_sha256": energy_policy_digest("borehole", owner_controls, decision_at),
            "fresh": decision["continuous_borehole_fresh"], "reason": decision["continuous_borehole_reason"]}
    def current_borehole_conditions(forecast=None, *, protection=None, _weather=None):
        from modules.telemetry.weather_service import get_weather_control_snapshot
        try:
            if _weather is None:
                weather, status = get_weather_control_snapshot(database_url, now=_aware(clock()), dry_interval_minutes=60)
                if status >= 400:
                    weather = {}
            else:
                weather = _weather
        except Exception:
            weather = {}
        try:
            from modules.telemetry.rootline_water_energy_plan import read_current_borehole_faults
            if protection is None:
                protection = read_current_borehole_faults(database_url, now=_aware(clock()),
                    clock=clock, include_evidence=True)
        except Exception:
            protection = {}
        return store("assess_borehole_conditions", {"weather_snapshot": weather,
            "forecast": forecast, "protection_safe": protection.get("safe"),
            "protection_evidence": protection})
    def current_borehole_facts(active):
        from modules.telemetry.rootline_owner_controls import owner_stop_for_execution
        from modules.telemetry.weather_service import get_weather_control_snapshot
        def weather(connection):
            packet, status = get_weather_control_snapshot(database_url, now=_aware(clock()),
                dry_interval_minutes=60, _connection=connection)
            return packet if status < 400 else {}
        # Only the existing production store may use this explicit read bundle.
        # Injected/custom stores retain their own owner-stop and reader contracts.
        def measured(name, reader):
            def call(connection):
                with timing("managed_borehole_"+name):
                    return reader(connection)
            return call
        readers = (
            ("energy", lambda connection: current_energy(_connection=connection)),
            ("protection", lambda connection: current_borehole_safety(_connection=connection)),
            ("owner_stop", lambda connection: owner_stop_for_execution(active,
                database_url=database_url, _connection=connection)),
            ("weather", weather))
        return _read_borehole_facts([(name, measured(name, reader)) for name, reader in readers],
            connect=lambda: connect_bounded_rootline_postgres(
                database_url=database_url, read_only=True, read_committed=True))

    def current_decision_time(selected):
        current = _aware(clock())
        if current.astimezone(ZA_TZ).date().isoformat() != str(selected):
            # The next normal cycle must load the new day's history and premix.
            # Supervision has already run; no new evidence cutoff is invented.
            raise ManagedDevicePlanningUnavailable({
                **_safe("managed_device_operating_date_changed"), "blocks_bc": False})
        return current
    # This token belongs only to this invocation, never a worker-global cache.
    # It admits preparation across fresh parent and auxiliary snapshots, not ON.
    import uuid
    preparation_token = uuid.uuid4().hex
    from modules.telemetry.rootline_stage_timings import StageTimings
    def timing(name):
        return stage_timings.stage(name) if type(stage_timings) is StageTimings else nullcontext()
    def observe_evidence(function):
        return (stage_timings.stage("managed_evidence")(function)
            if type(stage_timings) is StageTimings else function)
    @observe_evidence
    def build_evidence(*, pending_devices):
        try:
            read_at = _aware(clock())
            with timing("managed_source_reads"):
                evidence, selected, _planned_at = evidence_loader(
                    database_url=database_url, now=read_at, forecast_mode="live_only",
                    purpose="managed", pending_devices=sorted(pending_devices))
            evidence = _refresh_active_irrigation_readback(
                evidence, transport, read_at, clock=clock, only_when_due=True,
                injection_enabled="FERTILIZER-INJECTION-CH1" in pending_devices,
                preparation_token=preparation_token)
            decision_at = current_decision_time(selected)
            plan = project_saved_program_for_execution(evidence.get("saved_daily_plan"),
                evidence, now=decision_at)
        except Exception as exc:
            from modules.telemetry.rootline_cycle_budget import RootlineCycleDeadlineExceeded
            if isinstance(exc, RootlineCycleDeadlineExceeded):
                raise
            raise ManagedDevicePlanningUnavailable(
                {**_safe("managed_device_evidence_unavailable"), "blocks_bc": False}) from exc
        packet = {"irrigation_auxiliary_tasks": plan.get("irrigation_auxiliary_tasks") or [],
            "auxiliary_safety": {}, "auxiliary_contexts": {}}
        from modules.telemetry.rootline_auxiliary_management import closed_fertilizer_control_progress
        try:
            packet["closed_fertilizer_sequences"] = closed_fertilizer_control_progress(
                evidence.get("fertilizer_sequence_history") or [],
                operating_date=plan.get("operating_date"),
                zone_ids=[str(t.get("task_id") or "").removeprefix("irrigation_")
                    for t in (plan.get("daily_program") or {}).get("base_tasks", [])], now=decision_at)
        except Exception as exc:
            packet["fertilizer_summary_status"] = "terminal_summary_unproven"
            packet["fertilizer_summary_error_type"] = type(exc).__name__
        # Safety reads can consume time too. Assess the unchanged evidence at
        # the current clock; its observed timestamps and read cutoff stay intact.
        decision_at = current_decision_time(selected)
        executions = [row for row in evidence.get("fertilizer_executions") or []
                      if isinstance(row, dict)]
        from modules.telemetry.rootline_auxiliary_management import (
            mixing_daily_accounting, build_fertilizer_batch_lifecycle)
        batch = build_fertilizer_batch_lifecycle(
            observations=evidence.get("fertilizer_batch_observations"),
            executions=executions, now=decision_at)
        mixing = mixing_daily_accounting(executions, now=decision_at, batch=batch)
        packet["auxiliary_contexts"]["FERTILIZER-MIXER-CH2"] = {
            "owner_energy_policy_sha256": energy_policy_digest("mixer", evidence.get("owner_controls"), decision_at),
            "plan_generation": str(plan.get("generation") or plan.get("evidence_generation") or ""),
            "batch_generation": batch["batch_generation"],
            "reserved_mixing_seconds_today": mixing["reserved_seconds"],
            "mixing_history_valid": mixing["history_valid"],
            "verified_mixing_sessions_today": mixing["sessions"],
            "mixer_session": mixing["mixer_session"],
            "mixing_history_complete_through": evidence.get("fertilizer_history_complete_through"),
            "power_suitable": managed_energy_decision(evidence.get("power"), now=decision_at,
                owner_controls=evidence.get("owner_controls"))["mixing_eligible"],
        }
        active_irrigation = evidence.get("active_irrigation_context")
        if isinstance(active_irrigation, dict):
            from modules.telemetry.rootline_owner_auxiliary_policy import injection_policy_context
            active_irrigation = injection_policy_context(active_irrigation,
                evidence.get("owner_controls"), now=decision_at)
            packet["auxiliary_contexts"]["FERTILIZER-INJECTION-CH1"] = active_irrigation
            from modules.telemetry.rootline_auxiliary_management import fertilizer_control_progress
            packet["fertilizer_control_progress"] = fertilizer_control_progress(active_irrigation, now=decision_at)
        from modules.telemetry.rootline_auxiliary_management import build_auxiliary_eligibility
        flags = {key: str(source.get(key) or "").lower() == "true" for key in (
            "ROOTLINE_FERTILIZER_MIXING_ENABLED", "ROOTLINE_FERTILIZER_INJECTION_ENABLED")}
        for task in packet["irrigation_auxiliary_tasks"]:
            identity = str(task.get("auxiliary_device_id") or "")
            if (identity not in pending_devices or task.get("decision") != "Run now"
                    or identity not in packet["auxiliary_contexts"]):
                continue
            preflight = build_auxiliary_eligibility(task=task, safety=None,
                context=packet["auxiliary_contexts"][identity], flags=flags,
                now=current_decision_time(selected), _provider_preflight=True)
            if preflight.get("provider_read_required") is not True:
                # No safety evidence was read. Preserve a prerequisite refusal
                # through final admission instead of masking it as absent context.
                packet["auxiliary_safety"][identity] = {}
                continue
            contract = rootline_device_registry()[identity]
            try:
                from modules.telemetry.rootline_auxiliary_management import injection_preparation_observation
                gate = (injection_preparation_observation(active_irrigation,
                    now=current_decision_time(selected), admission_token=preparation_token)
                    if identity == "FERTILIZER-INJECTION-CH1" else nullcontext())
                with gate:
                    packet["auxiliary_safety"][identity] = transport.read_safety_configuration(
                        device_id=contract["device_id"], channel=contract["channel"], routine_read=True)
            except Exception:
                continue
        borehole_task = next((row for row in plan.get("candidate_tasks") or []
            if row.get("task_id") == "borehole"), {})
        interlocks = evidence.get("borehole_interlocks") or {}
        if ("BOREHOLE-1-MINI-R4-CH1" in pending_devices
                and str(source.get("ROOTLINE_BOREHOLE_ENABLED") or "").lower() == "true"):
            try:
                baseline = load_registered_borehole_baseline(connect_factory=connect_factory)
                decision_at = current_decision_time(selected)
                if baseline and (baseline.get("stop_mode") == "conditions"
                        or borehole_task.get("recommendation") == "Recommend"):
                    continuous = baseline.get("stop_mode") == "conditions"
                    conditions = current_borehole_conditions(evidence.get("forecast")) if continuous else None
                    # Observe before applying new-start gates: an already-ON output
                    # needs durable supervision even during a forecast deferral.
                    provider = None
                    if continuous:
                        from modules.telemetry.rootline_ewelink_request_budget import (
                            optional_observation, OptionalObservationDeferred)
                        try:
                            from modules.telemetry.rootline_command_acceptance import enabled
                            observation_scope = nullcontext()
                            if not enabled(source):
                                binding = _borehole_discovery_binding(baseline, conditions, interlocks,
                                    borehole_energy(evidence.get("power"), decision_at, continuous=True))
                                observation_scope = optional_observation("borehole_unowned_discovery", binding=binding)
                            with observation_scope:
                                provider = transport.read_output_state(
                                    device_id="1002851416", channel=1, routine_read=True)
                        except OptionalObservationDeferred as deferred:
                            packet["borehole_readiness"] = "borehole_unowned_discovery_deferred"
                            packet["borehole_discovery_next_read_at"] = deferred.next_read_at
                            packet["borehole_conditions"] = conditions
                            current_decision_time(selected)
                            return packet
                    adopting = continuous and isinstance(provider, dict) and (provider.get("state") == "ON"
                        or (provider.get("command_route") or {}).get("reported_output_state") == "ON")
                    if continuous and not adopting and (not isinstance(conditions, dict)
                            or conditions.get("start_eligible") is not True):
                        packet["borehole_readiness"] = (conditions or {}).get("reason", "borehole_conditions_unavailable")
                        packet["borehole_conditions"] = conditions
                        return packet
                    from modules.telemetry.rootline_borehole_commissioning import prepare_borehole_execution_plan
                    need = ({"eligible": (conditions or {}).get("start_eligible") is True,
                        "task_id": "borehole", "reason": (conditions or {}).get("reason")}
                        if continuous else {"eligible": borehole_task.get("recommendation") == "Recommend",
                            "task_id": "borehole", "reason": borehole_task.get("reason")})
                    request = dict(need=need, commissioned_baseline=baseline,
                        authority={"inside_standing_authority": True}, provider={},
                        interlocks=interlocks,
                        energy=borehole_energy(evidence.get("power"), decision_at, continuous=continuous),
                        concurrency={"borehole_claim_available": True},
                        requested_seconds=None if continuous else min(14400, int(baseline["maximum_routine_runtime_seconds"])),
                        execution_id="PENDING", now=decision_at)
                    preflight = prepare_borehole_execution_plan(**request)
                    if not adopting and any(not passed for gate, passed in preflight["gates"].items() if gate != "provider_off"):
                        packet["borehole_readiness"] = "borehole_prerequisites_unproven"
                        return packet
                    if not continuous:
                        provider = transport.read_output_state(device_id="1002851416", channel=1, routine_read=True)
                    decision_at = current_decision_time(selected)
                    # Ten hours is the independent fallback. Keep the existing
                    # planned supply window for a new start; an owner's already
                    # running output keeps its current native deadline instead.
                    requested = None if continuous else min(14400, int(baseline["maximum_routine_runtime_seconds"]))
                    if not continuous and provider.get("state") == "ON":
                        from modules.telemetry.rootline_borehole_commissioning import _borehole_provider_configuration
                        proof = _borehole_provider_configuration(provider, now=decision_at)
                        if proof:
                            requested = proof["native_auto_off_seconds"]
                    packet["borehole_execution"] = build_borehole_runtime_eligibility(
                        need=need, baseline=baseline,
                        authority={"inside_standing_authority": True}, provider=provider,
                        interlocks=interlocks,
                        energy=borehole_energy(evidence.get("power"), decision_at, continuous=continuous),
                        requested_seconds=requested, now=decision_at, conditions=conditions)
                elif not baseline:
                    packet["borehole_readiness"] = "canonical_commissioning_required"
            except Exception:
                packet["borehole_readiness"] = "canonical_protection_evidence_unavailable"
        from modules.telemetry.rootline_energy_policy import eskom_connector_readiness
        packet["eskom_connector"] = eskom_connector_readiness(source)
        # Optional read failures cannot hide a day change from the whole packet.
        current_decision_time(selected)
        return packet

    result = run_rootline_managed_device_cycle(evidence={}, transport=transport,
        environ=source, store=store, connect_factory=connect_factory, now=now,
        evidence_factory=build_evidence, allow_new_starts=allow_new_starts,
        allow_borehole_starts=allow_borehole_starts,
        energy_reader=current_energy,borehole_safety_reader=current_borehole_safety,clock=clock,
        borehole_conditions_reader=current_borehole_conditions,
        after_safety=after_safety, refresh_after_safety=refresh_after_safety, stage_timings=stage_timings,
        borehole_facts_reader=current_borehole_facts if store is rootline_irrigation_execution_store else None)
    short_auxiliary = result.get("short_auxiliary_duty_owned") is True
    if short_auxiliary and not allow_eskom_off:
        # Leave the next minute free to inherit the pulse before optional grid
        # reads/reporting. Existing owned OFF supervision has already run.
        return result
    def refresh_connectivity():
        with timing("controller_connectivity"):
            _refresh_one_controller_availability(transport, store, database_url, clock)
    def schedule_connectivity():
        if short_auxiliary:
            return
        if defer_controller_connectivity is None:
            refresh_connectivity()
        else:
            defer_controller_connectivity(refresh_connectivity)
    if str(source.get("ROOTLINE_ESKOM_ENABLED") or "").lower() != "true":
        schedule_connectivity()
        return result
    from modules.telemetry.rootline_device_spine import load_device_record
    from modules.telemetry.rootline_eskom_runtime import run_eskom_cycle
    from modules.telemetry.rootline_cycle_budget import cycle_budget, on_deadline, CYCLE_WORK_SECONDS
    from time import monotonic
    grid_deadline = on_deadline()
    if grid_deadline is None:
        grid_deadline = monotonic() + CYCLE_WORK_SECONDS
    if short_auxiliary:
        try:
            stop = _aware(datetime.fromisoformat(result["short_auxiliary_stop_deadline"].replace("Z", "+00:00")))
            if (stop - _aware(clock())).total_seconds() <= max(0.0, grid_deadline - monotonic()):
                return {**result, "eskom":{"status":"eskom_owned_shutdown_prioritized","hardware_commands":0}}
        except (KeyError, TypeError, ValueError):
            return {**result, "eskom":{"status":"eskom_owned_shutdown_prioritized","hardware_commands":0}}
    with timing("managed_grid"), cycle_budget(grid_deadline):
        try:
            from modules.telemetry.rootline_cycle_budget import (
                remaining_seconds, RootlineCycleDeadlineExceeded,
            )
            remaining_seconds()
            current_energy()
            canonical = load_device_record("ifttt_smartlife:smartlife_owner_account:"
                +str(source.get("ROOTLINE_ESKOM_DEVICE_ID") or "")+":1", connect_factory=connect_factory)
            grid = run_eskom_cycle(power=power_cache["value"],configuration=source,
                canonical=canonical,store=store,now=_aware(clock()),clock=clock,
                allow_new_commands=allow_new_starts and not short_auxiliary,
                allow_automatic_off=allow_eskom_off, owner_controls=power_cache.get("owner_controls"))
        except RootlineCycleDeadlineExceeded:
            grid = {"success":False,"status":"eskom_cycle_deadline_deferred","hardware_commands":0}
        except Exception:
            grid = {"success":False,"status":"eskom_readiness_unavailable","hardware_commands":0}
    # Grid exceptions remain local. They do not suppress gravity irrigation.
    schedule_connectivity()
    return {**result,"eskom":grid,
        "hardware_commands":result.get("hardware_commands",0)+grid.get("hardware_commands",0),
        "writes_farm_data":result.get("writes_farm_data") is True or grid.get("writes_farm_data") is True,
        "effects_unknown":result.get("effects_unknown") is True or grid.get("effects_unknown") is True}


def _managed_power_suitable(power, now=None, *, owner_controls=None):
    from modules.telemetry.rootline_energy_policy import managed_energy_decision
    return managed_energy_decision(power, now=now or datetime.now(timezone.utc), owner_controls=owner_controls)["mixing_eligible"]


def _refresh_active_irrigation_readback(evidence, transport, now, *, clock=None,
                                       only_when_due=False, injection_enabled=True,
                                       preparation_token=None):
    """Refresh only the exact canonical active B/C execution's ON evidence."""
    if not isinstance(evidence, dict):
        return evidence
    context = evidence.get("active_irrigation_context")
    if not isinstance(context, dict):
        return evidence
    from modules.telemetry.rootline_command_acceptance import command_parent_ready, route_valid, MODE
    if context.get("acceptance_mode") == MODE:
        refreshed = dict(evidence); updated = dict(context); updated["zone_output_evidence"] = {}
        updated.pop("injection_parent_read_failure", None)
        refreshed["active_irrigation_context"] = updated
        if not command_parent_ready(context, now=now, require_route=False):
            return refreshed
        try:
            current = transport.read_output_state(device_id=context["zone_device_id"], channel=context["zone_channel"])
            checked = _aware((clock or (lambda: datetime.now(timezone.utc)))())
            if route_valid(current, device_id=context["zone_device_id"], channel=context["zone_channel"], now=checked):
                updated["zone_output_evidence"] = current
        except Exception as exc:
            from modules.telemetry.rootline_failure_diagnostics import exception_failure
            updated["injection_parent_read_failure"] = exception_failure(exc)
        return refreshed
    # A failed fresh read must not leave historical ON evidence eligible.
    refreshed = dict(evidence); updated = dict(context)
    updated["zone_output_evidence"] = {}
    refreshed["active_irrigation_context"] = updated
    if only_when_due:
        from modules.telemetry.rootline_auxiliary_management import injection_parent_read_due, _pulse_limit
        # Disabling new pulses does not discard the final flush already owed
        # by a completed two-pulse sequence on this exact active parent.
        if ((not injection_enabled and context.get("completed_pulses") != _pulse_limit(context))
                or not injection_parent_read_due(context, now=now)):
            return refreshed
    device_id = str(context.get("zone_device_id") or "")
    channel = context.get("zone_channel")
    if not device_id or type(channel) is not int:
        return refreshed
    try:
        from modules.telemetry.rootline_ewelink_request_budget import execution_duty
        from modules.telemetry.rootline_auxiliary_management import injection_preparation_observation
        gate = (injection_preparation_observation(context, now=now,
            admission_token=preparation_token) if only_when_due else nullcontext())
        with gate, execution_duty({"execution_id": context.get("zone_execution_id")},
                deadline=context.get("irrigation_stop_deadline")):
            # Only initial pulse preparation uses persisted account binding.
            # Both output-bearing GETs remain fresh. Final flush and custom
            # transports retain their existing full-read contract.
            routine_parent = (only_when_due
                and context.get("completed_pulses") != _pulse_limit(context)
                and getattr(getattr(transport, "read_output_state", None), "__func__", None)
                    is RootlineIFTTTTransport.read_output_state)
            current = transport.read_output_state(device_id=device_id, channel=channel,
                **({"routine_read": True} if routine_parent else {}))
    except Exception:
        return refreshed
    # Production passes its independent clock. A read timestamp never advances
    # the clock or widens the future/stale evidence limits.
    checked_at = _aware((clock or (lambda: datetime.now(timezone.utc)))())
    from modules.telemetry.rootline_irrigation_lifecycle import controller_readback_time
    from modules.telemetry.rootline_ifttt_transport import irrigation_dependency_verified
    bound = {"device_id": device_id, "channel": channel,
        "execution_id": context.get("zone_execution_id"), "start_evidence": current}
    observed = controller_readback_time(bound, "start_evidence", "ON")
    if (not isinstance(current, dict) or current.get("authoritative") is not True
            or current.get("state") != "ON" or not (current.get("evidence_id")
                or current.get("response_digest")) or observed is None
            or not irrigation_dependency_verified(current, device_id=device_id,
                channel=channel, now=checked_at)):
        return refreshed
    updated["zone_output_evidence"] = {**current,
        "evidence_id": str(current.get("evidence_id") or current.get("response_digest")),
        "zone_execution_id": str(context.get("zone_execution_id") or ""),
        "observed_at": observed.isoformat()}
    refreshed["active_irrigation_context"] = updated
    return refreshed


@timed_control_call
def prepare_rootline_borehole_cycle(*, need, provider, interlocks, energy,
        requested_seconds, connect_factory, authority, now=None,
        store=rootline_irrigation_execution_store, environ=None, transport=None,
        token_store=None):
    """Advance Borehole 1 only through its exact standing-authority rail."""
    source = environ if environ is not None else os.environ
    if str(source.get("ROOTLINE_BOREHOLE_ENABLED") or "").lower() != "true":
        return {**_safe("borehole_authority_disabled"), "eligible": False}
    from modules.telemetry.rootline_borehole_commissioning import (
        advance_borehole_execution, build_borehole_runtime_eligibility,
        load_registered_borehole_baseline,
    )
    try:
        baseline = load_registered_borehole_baseline(connect_factory=connect_factory)
    except Exception:
        baseline = None
    if not baseline:
        return {**_safe("canonical_borehole_commissioning_unproven"), "eligible": False}
    artifact = build_borehole_runtime_eligibility(need=need, baseline=baseline,
        authority=authority, provider=provider, interlocks=interlocks, energy=energy,
        requested_seconds=requested_seconds, now=now)
    if artifact.get("eligible") is not True:
        return {**_safe("borehole_execution_gates_hold"),
            "execution_eligibility": artifact, "eligible": False}
    try:
        recorded = store("record_borehole_eligibility", artifact)
    except RootlineExecutionStoreUnavailable:
        return _execution_store_hold()
    if not isinstance(recorded, dict) or recorded.get("success") is not True:
        return {**_safe("borehole_eligibility_persistence_unproven"),
            "success": False, "eligible": False}
    transport = transport or RootlineIFTTTTransport(
        token_store=token_store or PostgresOAuthTokenStore(), environ=source)
    return advance_borehole_execution(eligibility=artifact, store=store,
        transport=transport, now=now)


def read_active_irrigation_weather(*, database_url, now, deadline_seconds=5):
    """Bounded canonical weather/policy reads; no provider or full-plan work."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    from modules.telemetry.rootline_bounded_read_group import run_bounded_read_group
    from modules.telemetry.rootline_operating_policy import PostgresPolicyStore, list_policy_review
    from modules.telemetry.weather_service import get_weather_control_snapshot

    def policy():
        store = PostgresPolicyStore(database_url=database_url,
            connect_factory=lambda url: connect_bounded_rootline_postgres(
                database_url=url, read_only=True))
        return list_policy_review(store=store)

    values = run_bounded_read_group({
        "weather": lambda: get_weather_control_snapshot(database_url=database_url, now=now),
        "policy": policy}, max_workers=2, deadline_seconds=deadline_seconds)
    weather, weather_status = values["weather"]
    policy, policy_status = values["policy"]
    return {"weather_snapshot": weather if weather_status < 400 else {},
            "policy_snapshot": policy if policy_status < 400 else {}}


def assess_active_irrigation_weather(packet, *, now, read_started_at=None, stop_mode=None):
    """Reassess original observation times against current versioned policy.

    This can retain or stop an already-owned execution. It never grants ON,
    replaces the admission dry interval, or treats forecast rain as current.
    """
    from modules.telemetry.rootline_daily_advisor import _active_policy_snapshot
    from modules.telemetry.weather_service import DEFAULT_WEATHER_SOURCE_ID
    now = _aware(now)
    packet = packet if isinstance(packet, dict) else {}
    snapshot = packet.get("weather_snapshot") or {}
    policy_packet = packet.get("policy_snapshot") or {}
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    policy_packet = policy_packet if isinstance(policy_packet, dict) else {}
    active_policy = policy_packet.get("active_policy")
    active_policy = active_policy if isinstance(active_policy, dict) else {}
    policy = _active_policy_snapshot(active_policy)
    current = snapshot.get("weather_current") or {}
    current = current if isinstance(current, dict) else {}
    source = current.get("source") or {}
    source = source if isinstance(source, dict) else {}
    values = current.get("current") or {}
    values = values if isinstance(values, dict) else {}
    release = snapshot.get("rain_release") or {}
    release = release if isinstance(release, dict) else {}
    flags = current.get("flags") or {}
    flags = flags if isinstance(flags, dict) else {}
    summary = current.get("summary") or {}
    summary = summary if isinstance(summary, dict) else {}
    observed = _active_weather_time(source.get("last_reading_at"))
    cutoff = _active_weather_time(snapshot.get("snapshot_cutoff"))
    activation = active_policy.get("activation") or {}
    activation = activation if isinstance(activation, dict) else {}
    effective = _active_weather_time(activation.get("effective_at"))
    rain = _active_weather_number(values.get("rain_rate_mm_h"))
    stale_minutes = _active_weather_number(source.get("stale_after_minutes"))
    live_rule = policy.get("live_rain_hold") if isinstance(policy, dict) else None
    live_rule = live_rule if isinstance(live_rule, dict) else {}
    threshold = _active_weather_number(live_rule.get("threshold_mm_per_hour"))
    proposal_digest = str(active_policy.get("proposal_sha256") or "")
    digest_valid = len(proposal_digest) == 64 and all(char in "0123456789abcdef" for char in proposal_digest)
    reason = "active_weather_dry"
    if (policy_packet.get("success") is not True or not policy or threshold is None or threshold < 0
            or not digest_valid or active_policy.get("proposal_id") != "ROOTLINE-POLICY-" + proposal_digest[:24].upper()
            or not str(activation.get("actor_identity") or "").strip()
            or type(active_policy.get("version")) is not int or active_policy["version"] < 1
            or effective is None or effective > now):
        reason = "active_weather_policy_unavailable"
    elif (snapshot.get("success") is not True or current.get("success") is not True
            or source.get("source_id") != DEFAULT_WEATHER_SOURCE_ID
            or release.get("source_id") != DEFAULT_WEATHER_SOURCE_ID
            or release.get("source") != "governed_local_weather_station"
            or observed is None or cutoff is None or not observed <= cutoff <= now
            or _active_weather_time(release.get("interval_end_at")) != observed
            or rain is None or rain < 0 or stale_minutes is None or stale_minutes <= 0):
        reason = "active_weather_unavailable"
    elif now-observed > timedelta(minutes=min(30, stale_minutes)):
        reason = "active_weather_stale"
    elif (release.get("availability") != "Available" or release.get("source_healthy") is not True
            or release.get("conflicting") is not False
            or str(summary.get("status") or "").lower() in {"offline", "error", "critical", "unavailable", "stale"}
            or any(flags.get(key) is True for key in (
                "station_stale", "telemetry_conflict", "provider_error", "source_unhealthy"))):
        reason = "active_weather_unhealthy_or_conflicting"
    elif rain > threshold:
        reason = "active_weather_rain_hold"
    material = {"contract_version": "rootline_active_weather.v1",
        "stop_required": (reason == "active_weather_rain_hold" if stop_mode == "scheduled"
            else reason != "active_weather_dry"), "reason": reason,
        "assessed_at": now.isoformat(), "read_started_at": _aware(read_started_at or now).isoformat(),
        "observed_at": observed.isoformat() if observed else None,
        "snapshot_cutoff": cutoff.isoformat() if cutoff else None,
        "source_id": source.get("source_id"), "rain_rate_mm_h": rain,
        "policy_proposal_id": active_policy.get("proposal_id"),
        "policy_version": active_policy.get("version"),
        "policy_sha256": active_policy.get("proposal_sha256"),
        "threshold_mm_per_hour": threshold,
        "snapshot_sha256": _digest(packet)}
    return {**material, "evidence_sha256": _digest(material)}


def _active_weather_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _active_weather_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _active_weather_revalidator(reader, database_url, clock):
    def revalidate(active):
        started = _aware(clock())
        deadline = _active_weather_time(active.get("primary_stop_deadline"))
        if deadline is not None and started >= deadline:
            # The coordinator checks its clock again; due OFF never waits for IO.
            return {"stop_required": False}
        seconds = min(5.0, (deadline-started).total_seconds()) if deadline else 5.0
        try:
            packet = (reader or read_active_irrigation_weather)(
                database_url=database_url, now=started, deadline_seconds=seconds)
        except Exception:
            packet = {}
        return assess_active_irrigation_weather(packet, now=_aware(clock()), read_started_at=started,
            stop_mode=active.get("stop_mode"))
    return revalidate


@timed_control_call
def supervise_rootline_active_execution(*, notify, environ=None, now=None,
        database_url=None, store=rootline_irrigation_execution_store,
        token_store=None, transport=None, outcome_reader=lambda _identity: None,
        readback=None, owner_user_id="", chat_id="", active_weather_reader=None, clock=None):
    """Supervise a previously claimed B/C obligation; never authorize a new ON.

    Disabling new autonomous starts does not abandon canonical shutdown duties.
    The coordinator reads the active identity once, and its active-only barrier
    cannot fall through to eligibility, claiming or a new segment.
    """
    source = environ if environ is not None else os.environ
    clock = clock or (lambda: datetime.now(timezone.utc))
    now = _aware(now or clock())
    canonical_url = str(database_url or source.get("DATABASE_URL") or "").strip()
    weather_revalidator = _active_weather_revalidator(active_weather_reader, canonical_url, clock)
    if not owner_user_id or owner_user_id != chat_id:
        return {**_safe("active_supervision_owner_binding_invalid"), "success": False,
                "active_execution_found": None}
    effects = {"hardware_commands": 0, "telegram_sends": 0,
               "active_supervision_write_attempted": False}
    def current_transport():
        nonlocal transport
        if transport is None:
            canonical_url = str(database_url or source.get("DATABASE_URL") or "").strip()
            transport = RootlineIFTTTTransport(
                token_store=token_store or PostgresOAuthTokenStore(canonical_url),
                environ=source, readback=readback)
        return transport

    class StopOnlyTransport:
        def set_state(self, **kwargs):
            if kwargs.get("state") != "OFF":
                raise ValueError("active_supervision_forbids_on")
            adapter = current_transport()
            effects["hardware_commands"] += 1
            return adapter.set_state(**kwargs)

        def read_output_state(self, **kwargs):
            return current_transport().read_output_state(**kwargs)

        @property
        def prepare_no_send_off(self):
            # Expose only native read-only preparation; ON remains forbidden.
            return getattr(current_transport(), "prepare_no_send_off", None)

    active_found = None
    def tracked_store(action, payload):
        nonlocal active_found
        if not action.startswith("load_"):
            effects["active_supervision_write_attempted"] = True
        result = store(action, payload)
        if action == "load_active":
            active_found = bool(result)
        return result

    def tracked_notify(state, execution):
        delivery = notify(state, execution)
        if isinstance(delivery, dict):
            effects["telegram_sends"] += int(delivery.get("telegram_sends") or
                (delivery.get("provider_delivery_confirmed") is True))
        return delivery

    try:
        result = advance_irrigation_execution(decision_id="", commissioning_id="",
            decision_reader=lambda _identity: {}, commissioning_reader=lambda _identity: {},
            store=tracked_store, transport=StopOnlyTransport(), notify=tracked_notify,
            outcome_reader=outcome_reader, now=now, active_only=True, clock=clock,
            active_weather_revalidator=weather_revalidator)
    except Exception as exc:
        # OFF or a durable write may already have happened. Preserve attempted
        # effects and uncertainty; never report a clean zero-effect failure.
        return {**_safe("active_irrigation_supervision_unproven"), "success": False,
            "error_type": type(exc).__name__, "active_execution_found": active_found,
            **effects, "writes_farm_data": None if effects["active_supervision_write_attempted"] else False,
            "write_state": "unknown" if effects["active_supervision_write_attempted"] else "none",
            "provider_effects_unknown": effects["hardware_commands"] > 0,
            "recovery_required": True}
    return {**result, "active_execution_found": active_found,
        "success": result.get("success") is True and result.get("status") in {
            "no_active_irrigation", "active_segment_owned", "segment_completed",
            "irrigation_command_duty_active", "irrigation_off_command_accepted",
            "segment_stopped_outcome_unconfirmed", "segment_stopped_for_weather",
            "active_execution_already_terminal", "interrupted_start_contained"},
        "hardware_commands": max(int(result.get("hardware_commands") or 0), effects["hardware_commands"]),
        "telegram_sends": max(int(result.get("telegram_messages") or 0), effects["telegram_sends"]),
        "active_supervision_write_attempted": effects["active_supervision_write_attempted"]}


def _canonical_irrigation_scope(function):
    """Keep per-cycle canonical A proof isolated across concurrent workers."""
    from functools import wraps
    @wraps(function)
    def scoped(*args, **kwargs):
        from modules.telemetry.rootline_device_registry import _canonical_irrigation_binding
        token = _canonical_irrigation_binding.set(None)
        try:
            # New-start reads happen in _current, after active shutdown duties.
            with timed_control_scope(kwargs.get("environ")):
                return function(*args, **kwargs)
        finally:
            _canonical_irrigation_binding.reset(token)
    return scoped


def _refresh_a_irrigation_binding(source, database_url, now):
    from modules.telemetry.rootline_device_registry import _canonical_irrigation_binding
    from modules.telemetry.rootline_ewelink_commissioned_baseline import load_canonical_a_irrigation_binding
    _canonical_irrigation_binding.set(None)
    if str(source.get("ROOTLINE_A_ENABLED") or "").lower() != "true":
        return
    database_url = str(database_url or source.get("DATABASE_URL") or "").strip()
    if not database_url:
        return
    try:
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
        binding = load_canonical_a_irrigation_binding(connect_factory=lambda:
            connect_bounded_rootline_postgres(database_url=database_url, read_only=True), now=now)
        _canonical_irrigation_binding.set(binding)
    except Exception:
        # An unavailable A proof never suppresses the independent B/C path.
        return


_admission_effects = ContextVar("rootline_irrigation_admission_effects", default=None)
_admission_eligibility_reader = ContextVar("rootline_admission_eligibility_reader", default=None)


class _ObservedAdmissionTransport:
    def __init__(self, transport, effects):
        self.transport, self.effects = transport, effects

    def set_state(self, **kwargs):
        self.effects["provider_command_attempts"] += 1
        result = self.transport.set_state(**kwargs)
        if isinstance(result, dict) and result.get("provider_command_attempted") is False:
            self.effects["provider_command_attempts"] -= 1
        return result

    def __getattr__(self, name):
        return getattr(self.transport, name)


def _bounded_irrigation_admission(function):
    """Keep new-start preparation within the actual caller's request budget."""
    from functools import wraps
    @wraps(function)
    def bounded(*args, **kwargs):
        from modules.telemetry.rootline_cycle_budget import (
            cycle_budget, remaining_seconds, RootlineCycleDeadlineExceeded,
        )
        original_store = kwargs.get("store", rootline_irrigation_execution_store)
        effects = {"canonical_write_attempted": False, "execution_claim_attempted": False,
            "provider_command_attempts": 0, "canonical_write_uncertain": False}
        def guarded_store(action, payload):
            remaining_seconds()
            if not action.startswith("load_"):
                effects["canonical_write_attempted"] = True
            if action == "claim_before_on":
                effects["execution_claim_attempted"] = True
            try:
                with _eligibility_reader_call(reader_capability, guarded_store, action):
                    value = original_store(action, payload)
            except BaseException:
                if not action.startswith("load_"):
                    effects["canonical_write_uncertain"] = True
                raise
            if (not action.startswith(("load_", "claim_"))
                    and (not isinstance(value, dict) or value.get("success") is not True)):
                effects["canonical_write_uncertain"] = True
            return value
        with cycle_budget():
            reader_capability = (_bind_eligibility_reader(original_store, guarded_store)
                if original_store is _NATIVE_EXECUTION_STORE else None)
            reader_token = _admission_eligibility_reader.set(reader_capability)
            token = _admission_effects.set(effects)
            try:
                result = function(*args, **{**kwargs, "store": guarded_store})
            except (RootlineCycleDeadlineExceeded, RootlineExecutionStoreUnavailable) as exc:
                expired = isinstance(exc, RootlineCycleDeadlineExceeded)
                if not expired:
                    try:
                        remaining_seconds()
                    except RootlineCycleDeadlineExceeded:
                        expired = True
                failure = _execution_store_hold(exc).get("irrigation_failure")
                result = {**({"irrigation_failure": failure} if failure else {}),
                    **_safe("execution_cycle_deadline_deferred" if expired
                    else "execution_store_degraded_hold"), "success": False,
                    "writes_farm_data": None if effects["canonical_write_attempted"] else False,
                    "canonical_write_state": "unknown" if effects["canonical_write_attempted"] else "none",
                    "current_segment_consumed": None if effects["execution_claim_attempted"] else False,
                    "hardware_commands": effects["provider_command_attempts"],
                    "effects_unknown": effects["provider_command_attempts"] > 0,
                    "provider_effects_unknown": effects["provider_command_attempts"] > 0,
                    "next_action_owner": "ROOTLINE", "next_trigger": "next_authenticated_minute"}
            except Exception as exc:
                if not effects["provider_command_attempts"]:
                    raise
                # A provider/readback adapter can raise after ON was attempted.
                # Preserve that attempt through the caller's generic fallback;
                # no successful start, shutdown or repeat ON can be inferred.
                result = {**_safe("execution_cycle_effects_unproven"), "success": False,
                    "error_type": type(exc).__name__, "writes_farm_data": None,
                    "canonical_write_state": "unknown", "current_segment_consumed": None,
                    "hardware_commands": effects["provider_command_attempts"],
                    "effects_unknown": True, "provider_effects_unknown": True,
                    "next_action_owner": "ROOTLINE", "next_trigger": "next_authenticated_minute"}
            finally:
                try:
                    _release_eligibility_reader(reader_capability)
                finally:
                    _admission_eligibility_reader.reset(reader_token)
                    _admission_effects.reset(token)
            if effects["canonical_write_uncertain"]:
                result = {**result, "success": False, "writes_farm_data": None,
                    "canonical_write_state": "unknown",
                    "current_segment_consumed": None if effects["execution_claim_attempted"] else False,
                    "next_action_owner": "ROOTLINE", "next_trigger": "next_authenticated_minute"}
            return {**result, **effects}
    return bounded


@_canonical_irrigation_scope
@_bounded_irrigation_admission
def run_rootline_execution_cycle(*, notify, environ=None, now=None, database_url=None,
                                 store=rootline_irrigation_execution_store,
                                 token_store=None, transport=None,
                                 outcome_reader=lambda _identity: None,
                                 evidence_loader=read_current_water_energy_evidence,
                                 readback=read_current_device, clock=None,
                                 owner_user_id="", chat_id="", next_reassessment_at="",
                                 observation_store=None, expected_artifact=None,
                                 authority_checker=None, active_weather_reader=None):
    source = environ if environ is not None else os.environ
    clock = clock or (lambda: datetime.now(timezone.utc))
    now = _aware(now or clock())
    token_store = token_store or PostgresOAuthTokenStore(database_url)
    transport = transport or RootlineIFTTTTransport(
        token_store=token_store, environ=source, readback=readback)
    _attach_controller_availability(transport, store, database_url or source.get("DATABASE_URL"), clock)
    effects = _admission_effects.get()
    if effects is not None:
        transport = _ObservedAdmissionTransport(transport, effects)
    from modules.telemetry.rootline_cycle_budget import mandatory_safety
    try:
        with mandatory_safety():
            active = store("load_active", None)
    except RootlineExecutionStoreUnavailable as exc:
        return _execution_store_hold(exc)
    if active:
        with mandatory_safety():
            return advance_irrigation_execution(decision_id="", commissioning_id="",
                decision_reader=lambda _identity: {}, commissioning_reader=lambda _identity: {},
                store=store, transport=transport, notify=notify,
                outcome_reader=outcome_reader, now=now, clock=clock, active_only=True,
                active_weather_revalidator=_active_weather_revalidator(active_weather_reader,
                    str(database_url or source.get("DATABASE_URL") or "").strip(), clock))
    if not any(str(source.get(flag) or "").lower() == "true"
            for flag in ("ROOTLINE_AUTONOMOUS_BC_ENABLED", "ROOTLINE_A_ENABLED", "ROOTLINE_E_ENABLED")):
        return _safe("autonomous_bc_disabled")
    if not owner_user_id or owner_user_id != chat_id:
        return _safe("canonical_observation_binding_invalid")
    authority_checker = authority_checker or _canonical_standing_authority_proven
    initial = _current(evidence_loader, readback, token_store, source, database_url, now, store,
        require_enabled=True, clock=clock, authority_checker=authority_checker)
    observation = _planning_observation(initial, owner_user_id, chat_id,
                                        next_reassessment_at)
    if observation_store is None:
        from modules.oom_sakkie.rootline_reassessment_store import rootline_reassessment_state_store
        observation_store = rootline_reassessment_state_store
    recorded = observation_store("record_observation", observation["identity"], observation)
    if not isinstance(recorded, dict) or recorded.get("success") is not True:
        return {**_safe("canonical_observation_persistence_unproven"), "success": False}
    artifact = initial["artifact"]
    if expected_artifact is not None and not _same_delegated_execution(
            expected_artifact, artifact):
        return _safe("delegated_execution_eligibility_changed")
    if artifact.get("eligible") is not True:
        blocked = _technical_block_alert(initial, artifact, store, notify,
                                         next_reassessment_at)
        return {**_safe(artifact.get("status") or "not_eligible"),
                "execution_eligibility": artifact, **blocked}
    canonical_database_url = str(database_url or source.get("DATABASE_URL") or "").strip()
    authority_checker = authority_checker or _canonical_standing_authority_proven
    if not authority_checker(canonical_database_url, artifact):
        return {**_safe("canonical_standing_authority_unproven"),
                "execution_eligibility": {**artifact, "eligible": False,
                    "command_authority": False, "hardware_control": False}}
    try:
        stored = store("record_eligibility", artifact)
    except RootlineExecutionStoreUnavailable as exc:
        return _execution_store_hold(exc)
    if not isinstance(stored, dict) or stored.get("success") is not True:
        return {**_safe("eligibility_persistence_unproven"), "success": False}
    zone = artifact["zone_id"]
    output, baseline, commissioning_id = _commissioned_output(zone, stop_mode=artifact.get("stop_mode"))
    decision = {"decision_id": "ROOTLINE-DECISION-" + artifact["eligibility_sha256"][:24].upper(),
        "decision": "Run now", "standing_authority": True, "zone_id": zone,
        "runtime_minutes": max(1, (artifact["maximum_duration_seconds"] + 59) // 60),
        "runtime_seconds": artifact["maximum_duration_seconds"],
        "execution_id": artifact["execution_id"], "eligibility_id": artifact["eligibility_id"],
        "evidence_generation": artifact["plan_generation"],
        "assessed_at": artifact["decision_at"], "commissioning_id": commissioning_id,
        "commissioning_generation": baseline["configuration_generation"],
        "execution_eligibility": artifact}
    decision["decision_sha256"] = _digest(decision)
    if scheduled_execution(artifact):
        commissioning = _timed_mapping_packet(output, commissioning_id)
    else:
        selected = next(row for row in initial["controller"]["channels"]
                        if row["channel"] == artifact["channel"])
        commissioning = {"commissioning_id": commissioning_id, "zone_id": zone,
            "channel": artifact["channel"], "firmware": initial["controller"]["firmware"],
            "native_inching_seconds": selected.get("native_auto_off_seconds"),
            **({"evidence": baseline.get("evidence", {})} if zone == "A12345" else
               {"accepted_controller_baseline": baseline})}
    native_transport = _native_bc_final_transport(transport, zone, readback, token_store, source,
        scheduled=scheduled_execution(artifact))

    def final_current():
        current_now = _aware(clock())
        current = _current(evidence_loader, readback, token_store, source,
            database_url, current_now, store, require_enabled=True, clock=clock,
            authority_checker=authority_checker, reconcile_stale=False,
            persist_resolutions=False)
        return current

    def revalidate(_decision):
        current = final_current()["artifact"]
        # Recheck current revocation after all fresh evidence/safety reads.
        # This invocation opens its own bounded transaction; no positive cache.
        if current.get("eligible") is True and not authority_checker(canonical_database_url, current):
            return {**current, "eligible": False, "command_authority": False,
                "hardware_control": False, "status": "canonical_standing_authority_unproven"}
        return current
    def native_revalidate(_decision):
        current = final_current()
        final = native_transport.final_bc_check(current["artifact"], current["controller"],
            device_id=output["device_id"], channel=output["channel"])
        # Revocation is checked after both fresh eligibility and safety projection.
        if final.artifact.get("eligible") is True and not authority_checker(
                canonical_database_url, final.artifact):
            raise ValueError("canonical_standing_authority_unproven")
        return final

    return advance_irrigation_execution(decision_id=decision["decision_id"],
        commissioning_id=commissioning_id, decision_reader=lambda _identity: decision,
        commissioning_reader=lambda _identity: commissioning, store=store,
        transport=transport, notify=notify, outcome_reader=outcome_reader,
        eligibility_revalidator=revalidate, now=_aware(clock()), clock=clock,
        native_final_revalidator=native_revalidate if native_transport is not None else None)


def _native_bc_final_transport(transport, zone, readback, token_store, source, *, scheduled=False):
    """Transparent observers may forward the native method; overrides may not."""
    allowed = zone in {"B12345", "C12345"} or (scheduled and timed_control_enabled(source)
        and zone in {"A12345", "E12345"})
    if not allowed or readback is not _NATIVE_CONTROLLER_READBACK:
        return None
    method = getattr(transport, "read_safety_configuration", None)
    native = getattr(method, "__self__", None)
    if (type(native) is not RootlineIFTTTTransport
            or getattr(method, "__func__", None) is not _NATIVE_BC_METHODS["read_safety_configuration"]
            or native.readback is not readback or native.token_store is not token_store
            or native.environ is not source):
        return None
    for name in ("final_bc_check", "_safety_from_snapshot", "_validated_snapshot", "_binding", "_channel", "_snapshot"):
        actual = getattr(native, name)
        if getattr(actual, "__func__", actual) is not _NATIVE_BC_METHODS[name]:
            return None
    return native


def _same_delegated_execution(expected, current):
    """Bind a delegated caller to the exact freshly rebuilt segment authority."""
    keys = ("acceptance_mode", "contract_version", "authority_source", "job_id", "job_sha256",
        "zone_id", "channel", "segment_identity", "current_segment",
        "segment_requested_seconds", "requested_total_duration_seconds",
        "governed_executable_duration_seconds", "expected_segment_count",
        "plan_generation", "source_plan_generation", "consumption_key")
    return (isinstance(expected, dict) and isinstance(current, dict)
        and expected.get("eligible") is True and current.get("eligible") is True
        and all(expected.get(key) == current.get(key) for key in keys))


@_canonical_irrigation_scope
def run_protected_rootline_segment(*, expected_artifact, notify, environ=None,
        now=None, database_url=None, store=rootline_irrigation_execution_store,
        token_store=None, transport=None, outcome_reader=lambda _identity: None,
        evidence_loader=read_current_water_energy_evidence, readback=read_current_device,
        clock=None, owner_user_id="", chat_id="", active_weather_reader=None):
    """Execute one owner-confirmed segment through the existing coordinator.

    This is not standing autonomy: the protected claim is the sole authority and
    the complete eligibility artifact must be rebuilt immediately before claim.
    """
    source=environ if environ is not None else os.environ
    clock=clock or (lambda: datetime.now(timezone.utc)); now=_aware(now or clock())
    if not owner_user_id or owner_user_id!=chat_id:
        return _safe("protected_owner_binding_invalid")
    try:
        expected_output = commissioned_irrigation_contract(expected_artifact.get("zone_id"))
    except ValueError:
        return _safe("protected_irrigation_boundary_invalid")
    if (expected_artifact.get("channel") != expected_output["channel"]
        or int(expected_artifact.get("current_segment") or 0) < 1
        or int(expected_artifact.get("segment_requested_seconds") or 0) not in range(1, 3600)
        or int(expected_artifact.get("requested_total_duration_seconds") or 0) < 1
        or int(expected_artifact.get("governed_executable_duration_seconds") or 0) < 1
        or int(expected_artifact.get("expected_segment_count") or 0) < 1):
        return _safe("protected_irrigation_boundary_invalid")
    token_store=token_store or PostgresOAuthTokenStore(database_url)
    try:
        active=store("load_active",None)
    except RootlineExecutionStoreUnavailable:
        return _execution_store_hold()
    if active:
        active_binding={
          "job_id":active.get("job_id"),"job_sha256":active.get("job_sha256"),
          "zone_id":active.get("zone_id"),"channel":active.get("channel"),
          "segment_identity":active.get("segment_identity"),
          "current_segment":active.get("current_segment"),
          "segment_requested_seconds":active.get("segment_requested_seconds"),
          "requested_total_duration_seconds":active.get("requested_total_duration_seconds"),
          "governed_executable_duration_seconds":active.get("governed_executable_duration_seconds"),
          "plan_generation":active.get("evidence_generation"),
          "controller_safety_generation":active.get("controller_safety_generation")}
        if any(active_binding.get(k)!=expected_artifact.get(k) for k in active_binding):
            return _safe("active_execution_conflicts_with_protected_claim")
        transport=transport or RootlineIFTTTTransport(token_store=token_store,environ=source,readback=readback)
        return advance_irrigation_execution(decision_id="",commissioning_id="",
          decision_reader=lambda _identity:{},commissioning_reader=lambda _identity:{},
          store=store,transport=transport,notify=notify,outcome_reader=outcome_reader,
          now=now,clock=clock,active_only=True,
          active_weather_revalidator=_active_weather_revalidator(active_weather_reader,
              str(database_url or source.get("DATABASE_URL") or "").strip(),clock))
    try:
        current=_current(evidence_loader,readback,token_store,source,database_url,now,store,clock=clock)
    except RootlineExecutionStoreUnavailable:
        return _execution_store_hold()
    artifact=current["artifact"]
    # A mandatory fresh provider read produces a new response/eligibility digest.
    # Bind the immutable governed job and segment here; the fresh artifact itself
    # remains fully validated and becomes the sole coordinator authority below.
    bound_keys=("job_id","job_sha256","zone_id","channel","segment_identity",
      "current_segment","segment_requested_seconds","requested_total_duration_seconds",
      "governed_executable_duration_seconds","plan_generation",
      "controller_safety_generation")
    if (artifact.get("eligible") is not True or artifact.get("current_segment")!=1
            or any(artifact.get(k)!=expected_artifact.get(k) for k in bound_keys)):
        return _safe("protected_irrigation_eligibility_changed")
    try:
        stored=store("record_eligibility",artifact)
    except RootlineExecutionStoreUnavailable:
        return _execution_store_hold()
    if not isinstance(stored,dict) or stored.get("success") is not True:
        return {**_safe("eligibility_persistence_unproven"),"success":False}
    zone=artifact["zone_id"]
    _output,baseline,commissioning_id=_commissioned_output(zone, stop_mode=artifact.get("stop_mode"))
    decision={"decision_id":"ROOTLINE-DECISION-"+artifact["eligibility_sha256"][:24].upper(),
      "decision":"Run now","standing_authority":True,"zone_id":zone,
      "runtime_minutes":max(1, (artifact["maximum_duration_seconds"] + 59) // 60),"runtime_seconds":artifact["maximum_duration_seconds"],
      "execution_id":artifact["execution_id"],"eligibility_id":artifact["eligibility_id"],
      "evidence_generation":artifact["plan_generation"],"assessed_at":artifact["decision_at"],
      "commissioning_id":commissioning_id,"commissioning_generation":baseline["configuration_generation"],
      "execution_eligibility":artifact}
    decision["decision_sha256"]=_digest(decision)
    selected=next(row for row in current["controller"]["channels"] if row["channel"]==artifact["channel"])
    commissioning={"commissioning_id":commissioning_id,"zone_id":zone,"channel":artifact["channel"],
      "firmware":current["controller"]["firmware"],"native_inching_seconds":selected.get("native_auto_off_seconds"),
      **({"evidence": baseline.get("evidence", {})} if zone == "A12345" else
         {"accepted_controller_baseline":baseline})}
    if scheduled_execution(artifact):
        commissioning = _timed_mapping_packet(_output, commissioning_id)
    transport=transport or RootlineIFTTTTransport(token_store=token_store,environ=source,readback=readback)
    def revalidate(_decision):
        return _current(evidence_loader,readback,token_store,source,database_url,
          _aware(clock()),store,clock=clock)["artifact"]
    return advance_irrigation_execution(decision_id=decision["decision_id"],
      commissioning_id=commissioning_id,decision_reader=lambda _identity:decision,
      commissioning_reader=lambda _identity:commissioning,store=store,transport=transport,
      notify=notify,outcome_reader=outcome_reader,eligibility_revalidator=revalidate,
      now=_aware(clock()),clock=clock)


def _current(evidence_loader, readback, token_store, source, database_url, now,
             store=rootline_irrigation_execution_store, *, require_enabled=False, clock=None,
             authority_checker=None, reconcile_stale=True, persist_resolutions=True):
    if require_enabled and timed_control_enabled(source):
        # Scheduled starts use their current registry/policy authority below.
        # Never carry a legacy native-A proof into this new-start scope.
        from modules.telemetry.rootline_device_registry import _canonical_irrigation_binding
        _canonical_irrigation_binding.set(None)
    else:
        _refresh_a_irrigation_binding(source, database_url, now)
    try:
        from modules.telemetry.rootline_bounded_read_group import (
            RootlineReadGroupDeadlineExceeded,
        )
        evidence, operating_date, generated_at = evidence_loader(
            database_url=database_url,now=now, forecast_mode="live_only")
    except Exception as exc:
        if isinstance(exc, RootlineReadGroupDeadlineExceeded):
            failure = RootlineExecutionStoreUnavailable("load_current_water_energy_evidence")
            failure.failure_diagnostics = {"cause_type": "RootlineReadGroupDeadlineExceeded"}
            raise failure from exc
        raise
    history = evidence.get("irrigation_history") if isinstance(evidence, dict) else None
    if ((isinstance(history, dict) and history.get("status") == "Unavailable")
            or (isinstance(evidence, dict) and evidence.get("database_read_failures"))):
        from modules.telemetry.rootline_failure_diagnostics import sanitize_input_failures
        failures = sanitize_input_failures(evidence.get("database_read_failure_sources"))
        legacy_failures = evidence.get("database_read_failures")
        if not failures and isinstance(legacy_failures, list):
            failures = sanitize_input_failures([{"source": "unattributed", "cause_type": cause}
                for cause in legacy_failures[:7]])
        if isinstance(history, dict) and history.get("status") == "Unavailable":
            failures.insert(0, {"source": "irrigation_history", "cause_type": history.get("reason")})
        failure = RootlineExecutionStoreUnavailable("load_canonical_irrigation_history")
        failure.failure_diagnostics = {"input_failures": sanitize_input_failures(failures)}
        raise failure
    if require_enabled and reconcile_stale:
        reconciled = _reconcile_contained_bc_parents(history=history, source=source,
            database_url=database_url, readback=readback, token_store=token_store,
            store=store, now=now, clock=clock,
            authority_checker=authority_checker or _canonical_standing_authority_proven)
        if reconciled:
            # The old packet remains evidence. Reload canonical history and
            # current planning inputs before any fresh execution decision.
            current = _current(evidence_loader, readback, token_store, source,
                database_url, _aware((clock or (lambda: datetime.now(timezone.utc)))()),
                store, require_enabled=True, clock=clock,
                authority_checker=authority_checker, reconcile_stale=False)
            return {**current, "parent_reconciliations": reconciled}
    plan = project_saved_program_for_execution(evidence.get("saved_daily_plan"),
        evidence, now=generated_at)
    if persist_resolutions:
        _persist_stale_parent_resolutions(plan, store)
    eligibility_args = dict(plan=plan, evidence=evidence,
        job_event_reader=lambda job_id: store("load_job_events", job_id),
        zone_containment_reader=lambda zone_id: store("load_zone_containment", zone_id),
        enabled_zone_ids=commissioned_irrigation_contracts(environ=source) if require_enabled else None)
    reader_capability = _admission_eligibility_reader.get()
    # Scheduled A/B/C/E use the same two read-only eligibility lookups.
    # Reuse only this builder's connection, closing it before provider I/O and
    # rebuilding a fresh scope for the final decision. Legacy A stays separate.
    scheduled = timed_control_enabled(source)
    scoped_zones = set(IRRIGATION_ZONE_IDS) if scheduled else {"B12345", "C12345"}
    scoped_reads = (require_enabled and reader_capability is not None
        and reader_capability.guarded_store is store
        and (scheduled or str(source.get("ROOTLINE_A_ENABLED") or "").lower() != "true")
        and bool(eligibility_args["enabled_zone_ids"])
        and set(eligibility_args["enabled_zone_ids"]).issubset(scoped_zones))
    def build_current_eligibility(**kwargs):
        with (_bounded_eligibility_reads(reader_capability, store)
                if scoped_reads else nullcontext()):
            return build_execution_eligibility(**eligibility_args, **kwargs)
    artifact = build_current_eligibility(controller=None,
        now=now, _provider_preflight=True)
    controller = {}
    if artifact.get("provider_read_required") is True:
        from modules.telemetry.rootline_command_acceptance import enabled
        if enabled(source) and readback is _NATIVE_CONTROLLER_READBACK:
            from modules.telemetry.rootline_home_assistant import read_registered_device
            controller = read_registered_device("100204e9bc", environ=source)
        else:
            controller = readback(token_store=token_store, environ=source, now=now,
                **({"routine_read": True} if persist_resolutions or (scheduled and readback is _NATIVE_CONTROLLER_READBACK) else {}))
        # Evaluate original evidence at the independent post-I/O clock. Never
        # refresh a weather/history timestamp merely because a request finished.
        checked_at = _aware((clock or (lambda: datetime.now(timezone.utc)))())
        if store is _NATIVE_EXECUTION_STORE and isinstance(controller, dict):
            availability = controller.get("controller_availability") or {}
            if availability.get("checked_at"):
                try:
                    from modules.telemetry.rootline_controller_availability import reconcile_controller_availability
                    reconcile_controller_availability("100204e9bc", availability, now=checked_at,
                        database_url=database_url)
                except Exception:
                    pass
        artifact = build_current_eligibility(controller=controller, now=checked_at)
    resolution = artifact.get("job_resolution") if isinstance(artifact, dict) else None
    if persist_resolutions and isinstance(resolution, dict):
        recorded = store("record_job_resolution", resolution)
        if not isinstance(recorded, dict) or recorded.get("success") is not True:
            raise RootlineExecutionStoreUnavailable("record_job_resolution")
    return {"evidence": evidence, "plan": plan, "controller": controller,
            "operating_date": str(operating_date), "generated_at": generated_at,
            "artifact": artifact}


def _reconcile_contained_bc_parents(*, history, source, database_url, readback,
        token_store, store, now, clock=None, authority_checker=None):
    """Retire interrupted claims using the existing locked OFF-only rail."""
    if (str(source.get("ROOTLINE_AUTONOMOUS_BC_ENABLED") or "").lower() != "true"
            or not isinstance(history, dict) or history.get("status") != "Available"):
        return []
    candidates = []
    for zone in ("B12345", "C12345"):
        for parent in ((history.get("zones") or {}).get(zone) or {}).get("contained_parent_jobs") or []:
            job = parent.get("job") if isinstance(parent, dict) else {}
            if isinstance(job, dict) and job.get("zone_id") == zone:
                candidates.append(parent)
    if not candidates:
        return []
    authority_checker = authority_checker or _canonical_standing_authority_proven
    approved = [parent for parent in candidates if authority_checker(
        str(database_url or source.get("DATABASE_URL") or ""), {
            "zone_id": parent["job"]["zone_id"],
            "channel": 1 if parent["job"]["zone_id"] == "B12345" else 2,
            "maximum_duration_seconds": 3599})]
    if not approved:
        return []
    from modules.telemetry.rootline_parent_job_resolution import record_contained_parent_cancellation
    try:
        controller = readback(token_store=token_store, environ=source, now=now)
    except Exception:
        return []
    reconciled = []
    for parent in approved:
        job = parent["job"]
        try:
            result = record_contained_parent_cancellation(parent=parent, controller=controller,
                authorization={"mission_id": "RMQ-20260813-04",
                    "decision": "cancel_unverified_remainder", "job_id": job["job_id"],
                    "job_sha256": job["job_sha256"],
                    "owner_principal": "ROOTLINE:owner-authorized-bc-reconciliation-20261102"},
                store=store, now=_aware((clock or (lambda: datetime.now(timezone.utc)))()))
        except (ValueError, RuntimeError):
            # Changed canonical parent or incomplete OFF stays contained. The
            # unrelated zone retains its own decision and next normal retry.
            continue
        reconciled.append(result["resolution"])
    return reconciled


def _persist_stale_parent_resolutions(plan, store):
    for task in (plan.get("candidate_tasks") or []):
        if not isinstance(task, dict):
            continue
        deferred = [*((parent, True) for parent in
            (task.get("stale_incomplete_parent_jobs") or [])),
            *((parent, False) for parent in (task.get("contained_parent_jobs") or []))]
        for parent, terminal in deferred:
            job = parent.get("job") if isinstance(parent, dict) else None
            projection = parent.get("projection") if isinstance(parent, dict) else None
            if not isinstance(job, dict) or not isinstance(projection, dict):
                raise RootlineExecutionStoreUnavailable("stale_parent_job_invalid")
            material = {"contract_version": "rootline_irrigation_job_resolution.v1",
                "resolution": "Deferred", "job_id": job.get("job_id"),
                "job_sha256": job.get("job_sha256"), "zone_id": job.get("zone_id"),
                "operating_date": job.get("operating_date"),
                "current_segment": projection.get("current_segment"),
                "expected_segment_count": job.get("expected_segment_count"),
                "cumulative_verified_runtime_seconds": projection.get(
                    "cumulative_verified_runtime_seconds"),
                "remaining_seconds": parent.get("remaining_seconds"),
                "reason": str(parent.get("resolution_reason") or
                    "parent_operating_date_elapsed_before_remaining_objective_completed")}
            if terminal:
                material["terminal"] = True
            else:
                material["source_plan_generation"] = plan.get("evidence_generation")
            digest = _digest(material)
            result = store("record_job_resolution", {**material,
                "resolution_sha256": digest,
                "execution_id": "ROOTLINE-JOB-RESOLUTION-" + digest[:24].upper()})
            if not isinstance(result, dict) or result.get("success") is not True:
                raise RootlineExecutionStoreUnavailable("record_stale_job_resolution")


def _commissioned_output(zone, *, stop_mode=None):
    if stop_mode == "scheduled":
        if not timed_control_enabled():
            raise ValueError("timed_control_disabled")
        output = commissioned_irrigation_contract(zone)
        return output, {"configuration_generation": 1}, "ROOTLINE-TIMED-MAPPING-" + output["contract_sha256"][:24].upper()
    # A legacy artifact retains its own commissioned baseline even after rollout.
    with timed_control_scope({"ROOTLINE_TIMED_CONTROL_ENABLED": "false"}):
        output = commissioned_irrigation_contract(zone)
    if zone == "A12345":
        return output, {"configuration_generation": output["commissioning_generation"],
            "evidence": output["commissioning_evidence"]}, output["commissioning_id"]
    baseline = commissioned_registered_device_baseline(output["device_id"])
    identities = ((baseline or {}).get("irrigation_commissioning_ids") or {})
    commissioning_id = identities.get(zone)
    if (not baseline or baseline.get("revoked") is not False
            or commissioning_id != output.get("commissioning_id")
            or baseline.get("configuration_generation") !=
               output.get("commissioning_generation")):
        raise ValueError("rootline_irrigation_commissioning_binding_invalid")
    return output, baseline, commissioning_id


def _canonical_standing_authority_proven(database_url, artifact):
    """Resolve the complete B/C evidence and explicit policy contract, or fail closed."""
    if not str(database_url or "").strip():
        return False
    try:
        from contextlib import nullcontext
        from modules.telemetry.rootline_device_spine import load_device_record
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
        from modules.telemetry.rootline_cycle_budget import cycle_budget
        import time
        with cycle_budget(time.monotonic()+12), connect_bounded_rootline_postgres(
                database_url=database_url, read_only=True) as connection:
            def connect():
                return nullcontext(connection)
            return _standing_authority_in_transaction(artifact, connect, load_device_record)
    except Exception:
        return False


def _standing_authority_in_transaction(artifact, connect, load_device_record):
    try:
        selected_zone = str((artifact or {}).get("zone_id") or "")
        commissioned_irrigation_contract(selected_zone)
        if scheduled_execution(artifact):
            output = rootline_device_registry().get(selected_zone)
            if not output or artifact.get("channel") != output["channel"]:
                return False
            key = f"ifttt_ewelink:ewelink_owner_account:{output['device_id']}:{output['channel']}"
            return canonical_timed_authority(load_device_record(key, connect_factory=connect),
                connect_factory=connect, identity=selected_zone,
                requested_seconds=artifact.get("maximum_duration_seconds"))
        keys = (("ifttt_ewelink:ewelink_owner_account:100204e9bc:4",)
            if selected_zone == "A12345" else (
                "ifttt_ewelink:ewelink_owner_account:100204e9bc:1",
                "ifttt_ewelink:ewelink_owner_account:100204e9bc:2"))
        records = [load_device_record(key, connect_factory=connect)["device_record"]
                   for key in keys]
        if any(record.get("standing_authority") is not True or
               record.get("commissioning_stage") != "standing_active"
               for record in records):
            return False
        selected_zone = str((artifact or {}).get("zone_id") or "")
        selected_channel = (artifact or {}).get("channel")
        expected = {"A12345": 4, "B12345": 1, "C12345": 2}
        selected = next((record for record in records
            if record.get("channel") == expected.get(selected_zone)), None)
        if (selected is None or selected_channel != expected.get(selected_zone)
                or selected.get("provider") != "ifttt_ewelink"
                or selected.get("provider_account_binding") != "ewelink_owner_account"
                or selected.get("device_id") != "100204e9bc"
                or selected.get("physical_effect") != selected_zone + " irrigation water flow"
                or selected.get("native_fail_stop_seconds") != 3599
                or selected.get("maximum_runtime_seconds") != 3599):
            return False
        envelopes = [record.get("authority_envelope") or {} for record in records]
        if len({(item.get("standing_authority_id"), item.get("version"))
                for item in envelopes}) != 1:
            return False
        with connect() as connection:
            with connection.cursor() as cursor:
                envelope = envelopes[0]
                cursor.execute("""select issuer,policy_payload,policy_sha256,active,revoked,
                    not exists(select 1 from app_private.rootline_authority_events e where
                      e.standing_authority_id=%s and e.version=%s and
                      e.event_type in ('revoked','superseded')) from
                    app_private.rootline_standing_authorities where
                    standing_authority_id=%s and version=%s""",
                    (envelope.get("standing_authority_id"), envelope.get("version"),
                     envelope.get("standing_authority_id"), envelope.get("version")))
                row = cursor.fetchone()
        if (not row or str(row[0]) != str(envelope.get("issuer") or "")
                or row[3] is not True or row[4] is True or row[5] is not True
                or str(row[2]) != str(envelope.get("policy_sha256") or "")):
            return False
        policy = row[1] if isinstance(row[1], dict) else {}
        if selected_zone == "A12345":
            return _a_authority_policy_proven(policy, artifact, keys)
        return _bc_authority_policy_proven(policy, artifact, keys)
    except Exception:
        return False


def _bc_authority_policy_proven(policy, artifact, keys):
    """Validate the exact, scope-preserving B/C standing-authority policy."""
    return (policy.get("contract_version") == "rootline_bc_standing_authority.v2"
            and set(policy.get("device_keys") or ()) == set(keys)
            and set(policy.get("zone_ids") or ()) == {"B12345", "C12345"}
            and set(policy.get("allowed_channels") or ()) == {1, 2}
            and policy.get("provider") == "ifttt_ewelink"
            and policy.get("provider_account_binding") == "ewelink_owner_account"
            and policy.get("device_id") == "100204e9bc"
            and type(policy.get("maximum_runtime_seconds")) is int
            and 0 < policy["maximum_runtime_seconds"] <= 3599
            and type((artifact or {}).get("maximum_duration_seconds")) is int
            and 0 < artifact["maximum_duration_seconds"] <= policy["maximum_runtime_seconds"]
            and policy.get("simultaneous_outputs_allowed") is False
            and policy.get("mutual_exclusion_required") is True
            and policy.get("missing_or_stale_reservoir_observation_is_hold") is False
            and policy.get("fresh_adverse_reservoir_evidence_is_hold") is True
            and policy.get("unproven_reservoir_water_credit_litres") == 0
            and policy.get("fresh_weather_and_rain_hold_required") is True
            and policy.get("current_plan_identity_required") is True
            and policy.get("application_timeout_required") is True
            and policy.get("provider_on_off_readback_required") is True
            and set(policy.get("explicit_exclusions") or ()) == {
                "fertilizer_injection", "fertilizer_mixing", "borehole_pump"}
            and bool(str(policy.get("emergency_off_owner") or "").strip())
            and bool(str(policy.get("emergency_off_procedure") or "").strip())
            and policy.get("provider_fail_stop_proven") is True
            and policy.get("physical_fail_safe_proven") is True
            and policy.get("power_restoration_off_proven") is True
            and policy.get("automatic_on_retry") is False)


def _a_authority_policy_proven(policy, artifact, keys):
    """A's own envelope cannot be inferred from the historical B/C v2 policy."""
    if (policy.get("contract_version") != "rootline_a_standing_authority.v1"
            or set(policy.get("device_keys") or ()) != set(keys)
            or set(keys) != {"ifttt_ewelink:ewelink_owner_account:100204e9bc:4"}
            or policy.get("zone_ids") != ["A12345"]
            or policy.get("allowed_channels") != [4]
            or artifact.get("zone_id") != "A12345" or artifact.get("channel") != 4
            or policy.get("water_supply") != "gravity_fed_downhill"
            or policy.get("own_operating_policy_required") is not True):
        return False
    # Reuse unchanged common safety requirements without treating B/C authority
    # as permission for A. Exact A scope/version was checked above.
    common = dict(policy, contract_version="rootline_bc_standing_authority.v2",
        device_keys=["ifttt_ewelink:ewelink_owner_account:100204e9bc:1",
                     "ifttt_ewelink:ewelink_owner_account:100204e9bc:2"],
        zone_ids=["B12345", "C12345"], allowed_channels=[1, 2])
    return _bc_authority_policy_proven(common, artifact, common["device_keys"])


def _safe(status):
    return {"success": True, "status": status, "hardware_commands": 0,
            "telegram_messages": 0, "writes_farm_data": False,
            "borehole_authority": False, "fertilizer_authority": False}


def _execution_store_hold(exc=None):
    diagnostics = {}
    if exc is not None:
        try:
            from modules.telemetry.rootline_failure_diagnostics import exception_failure
            diagnostics = {"irrigation_failure": exception_failure(exc)}
        except Exception:
            pass  # Diagnostic enrichment must not change the original hold.
    return {**diagnostics,**_safe("execution_store_degraded_hold"),
            "autonomous_on_enabled": False,
            "durable_execution_truth_loaded": False,
            "current_segment_consumed": False,
            "degraded": True}


def _planning_observation(initial, owner, chat, next_due):
    if not owner or owner != chat:
        return None
    plan, evidence = initial["plan"], initial["evidence"]
    operating_date = str(initial.get("operating_date") or evidence.get("operating_date")
                         or plan.get("operating_date") or "")
    generation = str(plan.get("evidence_generation") or "")
    cutoff = str((evidence.get("weather") or {}).get("observed_at") or "")
    tasks = {str(row.get("task_id") or "").removeprefix("irrigation_"): row
             for row in plan.get("candidate_tasks") or [] if isinstance(row, dict)}
    from modules.telemetry.rootline_irrigation_lifecycle import project_zone_lifecycle
    history = evidence.get("irrigation_history") or {}
    histories = history.get("zones") or {}
    zones = []
    zone_ids = IRRIGATION_ZONE_IDS
    for zone in zone_ids:
        task = tasks.get(zone, {})
        raw = str(task.get("zone_decision") or "Needs Data")
        decision = ("Not Due" if raw == "Completed" else raw
                    if raw in {"Run now", "Run later", "Hold", "Needs Data", "Not Due"}
                    else "Needs Data")
        artifact = initial["artifact"]
        per_zone = (artifact.get("zone_eligibility_reasons")
                    if isinstance(artifact.get("zone_eligibility_reasons"), dict) else {})
        if artifact.get("eligible") is True and artifact.get("zone_id") == zone:
            blocker = ""
        elif artifact.get("status") == "durable_parent_job_deferred" and decision == "Run now":
            blocker = str(per_zone.get(zone) or "run_projection_eligibility_invariant_failed")
            if blocker == "eligible_candidate":
                blocker = "run_projection_eligibility_invariant_failed"
        else:
            blocker = str(per_zone.get(zone) or artifact.get("status") or "")
        if blocker in {"execution_eligible","eligible_candidate"}:
            blocker=""
        zones.append({"zone_id": zone, "decision": "Run" if decision == "Run now" else decision,
            "zone_decision": raw,
            "reason": str(task.get("reason") or artifact.get("status") or
                          "No canonical zone task is available."),
            "planned_duration_minutes": task.get("planned_duration_minutes"),
            "feasible_window": task.get("preferred_window"),
            "eligibility_blocker": blocker,
            "lifecycle": project_zone_lifecycle(zone_id=zone, recommendation=task,
                history=histories.get(zone),
                execution=(histories.get(zone) or {}).get("latest_execution"),
                eligibility=artifact if artifact.get("zone_id") == zone else {},
                evidence_cutoff=history.get("snapshot_cutoff"),
                operating_date=operating_date)})
    material = {"operating_date": operating_date, "generation": generation,
                "evidence_cutoff": cutoff, "zones": zones}
    digest = _digest(material)
    identity_material = f"{owner}|{chat}|{operating_date}|{generation}|{cutoff}|{digest}"
    identity = "OOM-ROOTLINE-OBS-" + hashlib.sha256(identity_material.encode()).hexdigest()[:24].upper()
    return {"identity": identity, "owner_user_id": owner, "chat_id": chat,
        "operating_date": operating_date, "material_digest": digest,
        "result_id": str(plan.get("plan_identity") or generation),
        "evidence_generation": generation, "evidence_cutoff": cutoff,
        "next_reassessment_at": str(next_due or ""), "zones": zones,
        "delivery_state": "observation_only"}


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _technical_block_alert(initial, artifact, store, notify, next_due):
    blocker = str(artifact.get("status") or "")
    technical = {"controller_safety_not_dispatchable"}
    candidates = [row for row in initial["plan"].get("candidate_tasks") or []
                  if isinstance(row, dict) and row.get("zone_decision") == "Run now"]
    if blocker not in technical or not candidates:
        return {"telegram_messages": 0}
    task = min(candidates, key=lambda row: (int(row.get("rank") or 999), str(row.get("task_id") or "")))
    zone = str(task.get("task_id") or "").removeprefix("irrigation_")
    identity = "ROOTLINE-BLOCKED-" + _digest({"zone": zone, "blocker": blocker,
        "generation": initial["plan"].get("evidence_generation")})[:24].upper()
    payload = {"execution_id": identity, "zone_id": zone,
        "notification_state": "Blocked", "blocker": blocker,
        "owner_action_required": False, "next_reassessment_at": str(next_due or "")}
    claim = store("claim_notification", payload)
    if not isinstance(claim, dict) or claim.get("success") is not True or claim.get("created") is False:
        return {"telegram_messages": 0, "blocked_notification_identity": identity}
    try:
        delivery = notify("Blocked", payload)
        delivery = delivery if isinstance(delivery, dict) else {}
        provider_id = str(delivery.get("provider_message_id") or "")
        confirmed = delivery.get("provider_delivery_confirmed") is True and bool(provider_id)
        ambiguous = delivery.get("provider_delivery_ambiguous") is True
        outcome = "confirmed" if confirmed else "ambiguous" if ambiguous else "failed"
    except Exception:
        delivery = {}; confirmed = False; ambiguous = False; outcome = "failed"
    persisted = store("record_notification_delivery", {**payload, "delivery_confirmed": confirmed,
        "delivery_ambiguous": ambiguous, "delivery_outcome": outcome,
        "provider_message_id": str(delivery.get("provider_message_id") or "")})
    if not isinstance(persisted, dict) or persisted.get("success") is not True:
        return {"telegram_messages": 0, "blocked_notification_identity": identity,
                "success": False, "blocked_notification_confirmed": False,
                "blocked_notification_outcome": "persistence_unproven",
                "status": "blocked_notification_persistence_unproven"}
    return {"telegram_messages": int(confirmed), "blocked_notification_identity": identity,
            "blocked_notification_confirmed": confirmed,
            "blocked_notification_outcome": outcome}


def _timed_mapping_packet(output, identity):
    # This describes an owner-configured mapping, never physical commissioning.
    return {"commissioning_id": identity, "zone_id": output["identity"],
        "channel": output["channel"], "stop_mode": "scheduled",
        "mapping_sha256": output["contract_sha256"], "configuration_generation": 1}


def _borehole_discovery_binding(baseline, conditions, interlocks, energy):
    """Semantic eligibility/protection changes bypass idle discovery cadence.

    Canonical observations are still evaluated on every invocation. Their read
    timestamps and evidence hashes are not provider discovery invalidations.
    """
    conditions = conditions if isinstance(conditions, dict) else {}
    return {
        "provider_account_binding": "ewelink_owner_account",
        "device_id": "1002851416", "channel": 1,
        "baseline": {key: baseline.get(key) for key in (
            "current", "baseline_sha256", "commissioning_generation", "registry_generation", "stop_mode")},
        "conditions": {key: conditions.get(key) for key in (
            "start_eligible", "stop_required", "reason", "protection_safe",
            "last_owned_execution_id", "opportunity_id")},
        "interlocks": {key: interlocks.get(key) for key in (
            "manual_off_active", "manual_isolation_active", "dry_run_safe",
            "low_water_clear", "supply_pressure_safe", "full_tank_cutoff_fault")},
        "energy": {key: energy.get(key) for key in ("eligible", "fresh", "reason")},
    }
