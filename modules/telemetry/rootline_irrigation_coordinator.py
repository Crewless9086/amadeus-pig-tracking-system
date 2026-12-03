"""Durable coordinator for the existing ROOTLINE execution contract.

Effects are supplied by the canonical persistence, provider and Oom Sakkie
adapters. The coordinator never guesses readback and never retries ON.
"""
from __future__ import annotations
from modules.telemetry.rootline_timed_control import scheduled_execution, timed_control_enabled, MAX_IRRIGATION_SECONDS

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from modules.telemetry.rootline_irrigation_execution_contract import validate_commissioning
from modules.telemetry.rootline_cycle_budget import (
    ON_START_WINDOW_SECONDS, on_start_window_available,
)
from modules.telemetry.rootline_execution_authority import (
    equivalent_fresh_eligibility, validate_execution_eligibility,
)
from modules.telemetry.rootline_ewelink_commissioned_baseline import validate_commissioned_baseline
from modules.telemetry.rootline_auxiliary_management import (
    revalidate_auxiliary_execution_edge, validate_auxiliary_eligibility,
)
from modules.telemetry.rootline_irrigation_execution_store import (
    RootlineExecutionStoreUnavailable,
)
from modules.telemetry.rootline_device_registry import (
    commissioned_irrigation_contract, get_device_contract,
)
from modules.telemetry.rootline_ewelink_request_budget import (
    bind_execution_transport, prepare_execution_capacity,
)

from modules.telemetry.rootline_ifttt_transport import (
    NativeBCFinalCheck, validate_native_bc_snapshot,
)


MAX_MINUTES = 60
MAX_OFF_ATTEMPTS = 3
EMERGENCY_OFF_AUXILIARY_DEVICE_ID = "FERTILIZER-MIXER-CH2"
EMERGENCY_OFF_DEVICE_ID = "100204d497"
EMERGENCY_OFF_CHANNEL = "2"


def advance_irrigation_execution(*, decision_id, commissioning_id,
                                 decision_reader, commissioning_reader, store, transport,
                                 notify, outcome_reader=lambda _identity: None,
                                 eligibility_revalidator=lambda _decision: None, now=None,
                                 clock=None, active_only=False, active_weather_revalidator=None,
                                 native_final_revalidator=None):
    now = _aware(now or datetime.now(timezone.utc))
    clock = clock or (lambda: datetime.now(timezone.utc))
    try:
        active = store("load_active", None)
    except RootlineExecutionStoreUnavailable as exc:
        from modules.telemetry.rootline_failure_diagnostics import exception_failure
        return _result("execution_store_degraded_hold", commands=0, messages=0,
            autonomous_on_enabled=False, durable_execution_truth_loaded=False,
            current_segment_consumed=False, degraded=True,
            irrigation_failure=exception_failure(exc))
    if active:
        result = _recover_or_observe(active, store, bind_execution_transport(transport, active),
            notify, outcome_reader, now, clock=clock,
            active_weather_revalidator=active_weather_revalidator)
        return {**result, "active_execution_found": True} if active_only else result
    if active_only:
        # A safety tick must never turn a missing/disappearing execution into
        # permission to start another segment, even if a fresh plan is eligible.
        return _result("no_active_irrigation", commands=0, messages=0,
                       active_execution_found=False)
    decision = decision_reader(decision_id)
    commissioning_packet = commissioning_reader(commissioning_id)
    commissioning = _canonical_commissioning(commissioning_packet, commissioning_id, now)
    if not _eligible(decision, decision_id, commissioning, now):
        return _result("not_eligible", commands=0, messages=0)
    try:
        contained = store("load_zone_containment", decision["zone_id"]) or {}
    except RootlineExecutionStoreUnavailable:
        return _degraded_hold()
    if contained.get("contained") is True:
        if _release_configuration_containment(contained, decision, store, transport):
            return _result("zone_containment_released_reassess", commands=0, messages=0)
        return _result("zone_contained", commands=0, messages=0)
    try:
        output = commissioned_irrigation_contract(decision["zone_id"])
    except ValueError:
        return _result("irrigation_output_not_commissioned", commands=0, messages=0)
    if native_final_revalidator is not None:
        # Once selected, failure of the final native check never falls back to
        # an earlier proof or another provider read. No claim exists yet.
        try:
            final = native_final_revalidator(decision)
            preclaim_now = _aware(clock())
            if not _valid_native_final_check(final, decision, output, preclaim_now):
                return _result("provider_safety_readback_unavailable", commands=0, messages=0,
                               autonomous_on_enabled=False)
            revalidated = final.artifact
            if (not equivalent_fresh_eligibility(
                    decision.get("execution_eligibility"), revalidated, now=preclaim_now)
                    or revalidated.get("zone_id") != decision.get("zone_id")):
                return _result("execution_eligibility_changed", commands=0, messages=0)
        except Exception:
            return _result("provider_safety_readback_unavailable", commands=0, messages=0,
                           autonomous_on_enabled=False)
    else:
        safety = transport.read_safety_configuration(
            device_id=output["device_id"], channel=output["channel"])
        if not _safe_configuration(safety, decision["zone_id"],
                stop_mode=decision["execution_eligibility"].get("stop_mode"), now=_aware(clock())):
            return _result("provider_safety_readback_unavailable", commands=0, messages=0,
                           autonomous_on_enabled=False)
        # This read-only edge check is intentionally after provider safety and
        # immediately before the durable claim. It prevents a fresh rain Hold or
        # evidence-generation change from racing a previously eligible decision.
        revalidated = eligibility_revalidator(decision)
        preclaim_now = _aware(clock())
        if (not equivalent_fresh_eligibility(
                decision.get("execution_eligibility"), revalidated, now=preclaim_now)
                or revalidated.get("zone_id") != decision.get("zone_id")):
            return _result("execution_eligibility_changed", commands=0, messages=0)
    execution = {
        **({"acceptance_mode": decision["execution_eligibility"]["acceptance_mode"]} if decision["execution_eligibility"].get("acceptance_mode") else {}),
        "execution_id": decision["execution_id"], "eligibility_id": decision["eligibility_id"],
        "eligibility_sha256": decision["execution_eligibility"]["eligibility_sha256"],
        "consumption_key": decision["execution_eligibility"]["consumption_key"],
        "job_id": decision["execution_eligibility"]["job_id"],
        "job_sha256": decision["execution_eligibility"]["job_sha256"],
        "requested_total_duration_seconds": decision["execution_eligibility"][
            "requested_total_duration_seconds"],
        "governed_executable_duration_seconds": decision["execution_eligibility"][
            "governed_executable_duration_seconds"],
        "requested_total_duration_minutes": decision["execution_eligibility"][
            "requested_total_duration_minutes"],
        "expected_segment_count": decision["execution_eligibility"]["expected_segment_count"],
        "current_segment": decision["execution_eligibility"]["current_segment"],
        "segment_number": decision["execution_eligibility"]["current_segment"],
        "segment_identity": decision["execution_eligibility"]["segment_identity"],
        "segment_requested_seconds": decision["execution_eligibility"]["segment_requested_seconds"],
        "controller_safety_generation": decision["execution_eligibility"][
            "controller_safety_generation"],
        "cumulative_verified_runtime_seconds": decision["execution_eligibility"][
            "cumulative_verified_runtime_seconds"],
        "predecessor_off_rearm_verified": decision["execution_eligibility"][
            "predecessor_off_rearm_verified"],
        "operating_date": decision["execution_eligibility"]["operating_date"],
        "evidence_generation": decision["evidence_generation"], "zone_id": decision["zone_id"],
        "device_id": output["device_id"], "channel": output["channel"],
        "planned_runtime_minutes": decision["runtime_minutes"],
        "planned_runtime_seconds": decision["runtime_seconds"],
        "claimed_at": preclaim_now.isoformat(),
        "primary_stop_deadline": (preclaim_now + timedelta(seconds=decision["runtime_seconds"])).isoformat(),
        **({"stop_mode": "scheduled"} if scheduled_execution(decision["execution_eligibility"]) else {}),
        "native_fail_stop_deadline": (None if scheduled_execution(decision["execution_eligibility"]) else
            (preclaim_now + timedelta(seconds=commissioning["native_inching_seconds"])).isoformat()),
        "commissioning_id": commissioning_id,
        "state": "claimed", "on_attempts": 0, "off_attempts": 0,
    }
    if not prepare_execution_capacity(transport, execution):
        from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
        failure = sanitize_failure(execution.pop("_provider_capacity_failure", None))
        return _result("provider_capacity_unavailable", commands=0, messages=0,
            **({"irrigation_failure": failure} if failure else {}))
    transport = bind_execution_transport(transport, execution)
    try:
        claim = store("claim_before_on", execution)
    except RootlineExecutionStoreUnavailable:
        return _degraded_hold(consumption_unknown=True)
    if claim.get("created") is not True:
        return _result("execution_claim_conflict", commands=0, messages=0)
    from modules.telemetry.rootline_cycle_budget import (
        mandatory_safety, remaining_seconds, RootlineCycleDeadlineExceeded,
    )
    try:
        remaining_seconds()
        from modules.telemetry.rootline_command_acceptance import command_execution
        def dispatch():
            return transport.set_state(device_id=execution["device_id"], channel=execution["channel"], state="ON",
                idempotency_key=execution["execution_id"] + ":ON")
        accepted = store("dispatch_irrigation_on_edge", {**execution, "dispatch": dispatch}) if command_execution(execution) else dispatch()
    except RootlineCycleDeadlineExceeded:
        accepted = {"accepted_unambiguous": False, "provider_command_attempted": False,
            "status": "execution_cycle_deadline_deferred"}
    # A consumed claim owns durable reconciliation and bounded OFF, even when
    # optional admission time was exhausted at its final sender edge.
    with mandatory_safety():
        return _finish_irrigation_start(execution, accepted, store, transport, notify)


def _finish_irrigation_start(execution, accepted, store, transport, notify):
    recorded = store("record_on_outcome", {**execution, "on_attempts": 1, "on_outcome": accepted})
    if not isinstance(recorded, dict) or recorded.get("success") is not True:
        raise RootlineExecutionStoreUnavailable("record_on_outcome")
    from modules.telemetry.rootline_command_acceptance import command_execution, accepted as command_accepted
    if command_execution(execution):
        if accepted.get("provider_command_attempted") is False and accepted.get("status") == "controller_not_sent":
            return _retire_unsent_execution(execution, store, transport)
        if command_accepted(accepted, execution, "ON"):
            active = {**execution, "state": "Active", "on_attempts": 1,
                "command_on_receipt": accepted, "physical_state": "Unverified"}
            from modules.telemetry.rootline_camp_confirmation import confirmation
            proof = confirmation(active, {}, now=_timestamp(accepted["accepted_at"]))
            if proof is not None:
                active["controller_confirmation"] = proof
            marked = store("mark_active", active)
            if not isinstance(marked, dict) or marked.get("success") is not True:
                return _recover_command_irrigation(execution, store, transport, notify,
                    datetime.now(timezone.utc), reason="active_persistence_unproven")
            delivery = _notify(notify, store, "Started" if proof is not None else "Requested", active)
            return _result("irrigation_on_command_accepted", commands=1,
                messages=delivery["confirmed"], execution=active, notification=delivery)
        return _recover_command_irrigation(execution, store, transport, notify,
            datetime.now(timezone.utc), reason="on_command_failed_or_unknown")
    if execution.get("provider_capacity_permit") and accepted.get("provider_command_attempted") is False:
        return _retire_unsent_execution(execution, store, transport)
    if accepted.get("accepted_unambiguous") is not True:
        # Never issue another ON. OFF recovery is safe even after ambiguous ON.
        store("contain_zone", {**execution, "state": "ambiguous",
              "shutdown_verified": False, "reason": "ambiguous_on",
              "transport_status": accepted.get("status")})
        recovery = _bounded_off(execution, store, transport)
        try:
            shutdown = transport.read_output_state(device_id=execution["device_id"], channel=execution["channel"])
        except Exception:
            shutdown = {"authoritative": False, "state": "Unknown"}
        verified = shutdown.get("authoritative") is True and shutdown.get("state") == "OFF"
        store("record_ambiguous_shutdown", {**execution, "state": "ambiguous",
              "shutdown_verified": verified, "shutdown_evidence": shutdown})
        delivery = _notify(notify, store, "Intervention", {**execution,
            "reason": "ambiguous_on", "recovery": recovery, "shutdown_verified": verified})
        return _result("ambiguous_on_contained" if verified else "ambiguous_on_shutdown_unverified",
                       commands=1 + recovery["commands"], messages=delivery["confirmed"],
                       notification=delivery)
    started = transport.read_output_state(device_id=execution["device_id"], channel=execution["channel"])
    if started.get("authoritative") is not True or started.get("state") != "ON":
        store("record_start_unverified", {**execution, "on_attempts": 1,
              "provider_acceptance": accepted, "output_readback": started})
        recovery = _bounded_off(execution, store, transport)
        store("contain_zone", {**execution, "state": "ambiguous", "shutdown_verified": False})
        delivery = _notify(notify, store, "Intervention", {**execution,
            "reason": "start_unverified", "recovery": recovery})
        return _result("start_unverified_contained", commands=1 + recovery["commands"],
                       messages=delivery["confirmed"], notification=delivery)
    active_execution = {**execution, "state": "Active", "on_attempts": 1,
                        "start_evidence": started}
    marked = store("mark_active", active_execution)
    if not isinstance(marked, dict) or marked.get("success") is not True:
        raise RootlineExecutionStoreUnavailable("mark_active")
    delivery = _notify(notify, store, "Started", active_execution)
    return _result("segment_started", commands=1, messages=delivery["confirmed"],
                   execution=active_execution, notification=delivery,
                   autonomous_on_enabled=True, writes_farm_data=True)


def advance_auxiliary_execution(*, eligibility, store, transport, revalidate=None, now=None,
                                stop_for_energy=False, clock=None, auxiliary_device_id=None,
                                expected_execution_id=None, stop_for_deadline=None, expected_stop_deadline=None):
    """Advance one typed irrigation-auxiliary execution on the existing rail.

    This function owns no planner or provider mapping.  It consumes one
    planner-minted artifact, uses caller-supplied canonical effects, and
    contains only the auxiliary device on failure.  B/C shutdown ownership is
    never removed.
    """
    now = _aware(now or datetime.now(timezone.utc))
    clock = clock or (lambda: datetime.now(timezone.utc))
    selected = auxiliary_device_id or (eligibility or {}).get("auxiliary_device_id")
    active = store("load_active_auxiliary", selected)
    if active:
        if ((selected and active.get("auxiliary_device_id") != selected)
                or (expected_execution_id and active.get("execution_id") != expected_execution_id)
                or (expected_stop_deadline is not None
                    and active.get("primary_stop_deadline") != expected_stop_deadline)):
            return _aux_result("auxiliary_recovery_identity_changed", state="Intervention")
        return _recover_auxiliary(active, store, bind_execution_transport(transport, active),
            now, stop_for_energy=stop_for_energy, clock=clock, stop_for_deadline=stop_for_deadline)
    if expected_execution_id:
        return _aux_result("auxiliary_recovery_already_terminal")
    artifact = validate_auxiliary_eligibility(eligibility, now=now)
    if not artifact:
        return _aux_result("auxiliary_not_eligible")
    containment=store("load_auxiliary_containment",artifact["auxiliary_device_id"])
    if isinstance(containment,dict) and containment.get("contained") is True:
        return _recover_auxiliary_startup_hold(containment, artifact, store, transport)
    if not callable(revalidate):
        return _aux_result("auxiliary_edge_revalidation_unavailable")
    current_context=revalidate(artifact)
    try:
        current_safety=transport.read_safety_configuration(
            device_id=artifact["device_id"],channel=artifact["channel"])
    except Exception:
        current_safety={}
    now = _aware(clock())
    if not revalidate_auxiliary_execution_edge(artifact,current_context=current_context,
            current_safety=current_safety,now=now):
        return _aux_result("auxiliary_edge_revalidation_failed")
    execution = {**({"acceptance_mode": artifact["acceptance_mode"]} if artifact.get("acceptance_mode") else {}), "execution_id":artifact["execution_id"],
        "eligibility_id":artifact["eligibility_id"],
        "consumption_key":artifact["consumption_key"],
        "auxiliary_device_id":artifact["auxiliary_device_id"],
        "device_type":artifact["device_type"],"device_id":artifact["device_id"],
        "channel":artifact["channel"],"zone_id":artifact.get("zone_id"),
        "job_id":artifact.get("job_id"),"job_sha256":artifact.get("job_sha256"),
        "segment_identity":artifact.get("segment_identity"),
        "zone_execution_id":artifact.get("zone_execution_id"),
        "pulse_number":artifact.get("pulse_number"),
        **({"stop_mode":"scheduled","phase_number":artifact.get("phase_number"),
            "eligibility_sha256":artifact["eligibility_sha256"]} if artifact.get("stop_mode")=="scheduled" else {}),
        "batch_generation":artifact.get("batch_generation"),
        **({"mixer_session":artifact["mixer_session"]} if artifact.get("mixer_session") is not None else {}),
        **({"injection_policy": artifact["injection_policy"]} if artifact.get("injection_policy") is not None else {}),
        "maximum_duration_seconds":artifact["maximum_duration_seconds"],
        "claimed_at":now.isoformat(),"primary_stop_deadline":(
            now+timedelta(seconds=artifact["maximum_duration_seconds"])).isoformat(),
        "state":"claimed","on_attempts":0,"off_attempts":0}
    if (execution.get("device_type") == "fertilizer_injection_valve"
            and not _injection_parent_still_on(execution, store, transport, now, clock=clock)):
        return _aux_result("auxiliary_irrigation_dependency_unproven")
    now = _aware(clock())
    if not revalidate_auxiliary_execution_edge(artifact, current_context=current_context,
            current_safety=current_safety, now=now):
        return _aux_result("auxiliary_edge_revalidation_failed")
    execution.update(claimed_at=now.isoformat(), primary_stop_deadline=(
        now+timedelta(seconds=artifact["maximum_duration_seconds"])).isoformat())
    from modules.telemetry.rootline_command_acceptance import INJECTOR_TARGET_V1, INJECTOR_TARGET_V2, injector_target_claim
    proposed = {**execution, "injector_timing_contract": INJECTOR_TARGET_V2 if execution.get("injection_policy") is not None else INJECTOR_TARGET_V1}
    if injector_target_claim(proposed):
        execution = proposed
    if not on_start_window_available():
        return _aux_result("auxiliary_start_budget_unavailable")
    if not prepare_execution_capacity(transport, execution):
        return _aux_result("provider_capacity_unavailable")
    transport = bind_execution_transport(transport, execution)
    if not on_start_window_available():
        # No canonical claim or ON exists. The never-attempted pre_on reserve
        # retains its existing 30-second expiry and next-admission cleanup.
        return _aux_result("auxiliary_start_budget_unavailable")
    claim=store("claim_auxiliary_before_on",execution)
    if not isinstance(claim,dict) or claim.get("created") is not True:
        reason = claim.get("status") if isinstance(claim,dict) else None
        return _aux_result("auxiliary_claim_conflict", claim_status=reason if reason in {
            "eligibility_already_consumed", "mixer_session_history_changed", "daily_mixing_budget_unavailable",
            "auxiliary_active", "auxiliary_contained", "shared_fertilizer_pump_busy", "canonical_auxiliary_claim_unproven",
            "eligible_irrigation_segment_not_active", "pulse_already_claimed"} else "claim_not_created")
    def dispatch():
        # The snapshot may change after claim; recheck inside the existing
        # atomic command fence immediately before the provider ON request.
        if (execution.get("device_type") == "fertilizer_injection_valve"
                and not _injection_parent_still_on(execution, store, transport,
                    _aware(clock()), clock=clock)):
            return {"accepted_unambiguous": False,
                "status": "auxiliary_irrigation_dependency_unproven",
                "provider_command_attempted": False}
        # A slow final provider read can consume programme/flush time or age
        # the original evidence. Revalidate at the actual command edge.
        edge_now = _aware(clock())
        if (not timedelta(0) <= edge_now-_timestamp(execution["claimed_at"]) <= timedelta(seconds=ON_START_WINDOW_SECONDS)
                or edge_now >= _timestamp(execution["primary_stop_deadline"])):
            return {"accepted_unambiguous": False, "status": "auxiliary_start_window_expired",
                "provider_command_attempted": False}
        if not revalidate_auxiliary_execution_edge(artifact,
                current_context=current_context, current_safety=current_safety,
                now=edge_now):
            return {"accepted_unambiguous": False,
                "status": "auxiliary_edge_revalidation_failed",
                "provider_command_attempted": False}
        return transport.set_state(device_id=execution["device_id"],
            channel=execution["channel"], state="ON",
            idempotency_key=execution["execution_id"]+":ON")
    accepted=store("dispatch_auxiliary_on_edge",{**execution,"dispatch":dispatch})
    from modules.telemetry.rootline_command_acceptance import (
        command_execution, accepted as command_accepted, injector_target_binding)
    target_claim = injector_target_claim(execution)
    try:
        recorded = store("record_auxiliary_on_outcome",{**execution,"on_attempts":1,"on_outcome":accepted})
    except Exception:
        if not target_claim:
            raise
        recorded = None
    if command_execution(execution):
        active = execution
        if accepted.get("provider_command_attempted") is False and accepted.get("status") == "controller_not_sent":
            return _retire_unsent_execution(execution, store, transport)
        known_unsent = (accepted.get("provider_command_attempted") is False and (
            accepted.get("provider") == "rootline_backend"
            and accepted.get("no_send_contract") == "rootline_locked_auxiliary_rejection.v1"
            or accepted.get("provider") == "home_assistant"
            and accepted.get("status") == "home_assistant_command_not_sent"))
        if known_unsent and isinstance(recorded, dict) and recorded.get("success") is True:
            try:
                retired = store("retire_controller_not_sent", execution)
            except Exception:
                retired = None
            if isinstance(retired, dict) and retired.get("success") is True:
                return _aux_result("execution_not_dispatched", execution=retired["execution"],
                    writes_farm_data=retired.get("created") is True, automatic_on_retry=False)
        if command_accepted(accepted, execution, "ON"):
            active = {**execution, "state": "Active", "on_attempts": 1,
                "command_on_receipt": accepted, "physical_state": "Unverified"}
            try:
                marked = (store("mark_auxiliary_active", active) if not target_claim or
                    isinstance(recorded, dict) and recorded.get("success") is True else None)
            except Exception:
                if not target_claim:
                    raise
                marked = None
            if isinstance(marked, dict) and marked.get("success") is True:
                canonical = marked.get("execution") if target_claim else active
                if (isinstance(canonical, dict) and (not target_claim or
                        injector_target_binding(canonical) is not None
                        and _aware(clock()) < _timestamp(execution["primary_stop_deadline"]))):
                    return _aux_result("auxiliary_on_command_accepted", commands=1, state="Started", execution=canonical)
        return _finish_command_auxiliary(active, store, transport, now=_aware(clock()),
            reason="on_command_failed_or_unknown")
    if execution.get("provider_capacity_permit") and accepted.get("provider_command_attempted") is False:
        return _retire_unsent_execution(execution, store, transport)
    if accepted.get("accepted_unambiguous") is not True:
        recovery=_bounded_auxiliary_off(execution,store,transport)
        shutdown=_read_auxiliary_output(execution,transport)
        verified=shutdown.get("authoritative") is True and shutdown.get("state")=="OFF"
        store("contain_auxiliary_device",{**execution,"reason":"ambiguous_on",
            "shutdown_verified":verified,"shutdown_evidence":shutdown})
        store("record_auxiliary_exception",{**execution,"reason":"ambiguous_on",
            "fertilizer_debt":True,"shutdown_verified":verified})
        return _aux_result("auxiliary_ambiguous_on_contained" if verified
            else "auxiliary_shutdown_intervention_required",
            commands=(0 if accepted.get("provider_command_attempted") is False else 1)+recovery["commands"],
            state="Intervention",fertilizer_debt=True,auxiliary_contained=True)
    started=_read_auxiliary_output(execution,transport)
    if started.get("authoritative") is not True or started.get("state")!="ON":
        recovery=_bounded_auxiliary_off(execution,store,transport)
        store("contain_auxiliary_device",{**execution,"reason":"start_unverified",
            "shutdown_verified":False})
        return _aux_result("auxiliary_start_unverified",commands=1+recovery["commands"],
            state="Intervention",fertilizer_debt=True,auxiliary_contained=True)
    active={**execution,"state":"Active","on_attempts":1,"start_evidence":started}
    marked=store("mark_auxiliary_active",active)
    if not isinstance(marked,dict) or marked.get("success") is not True:
        recovery=_bounded_auxiliary_off(active,store,transport)
        shutdown=_read_auxiliary_output(active,transport)
        store("contain_auxiliary_device",{**active,"reason":"active_persistence_unproven",
            "shutdown_verified":shutdown.get("authoritative") is True and shutdown.get("state")=="OFF",
            "shutdown_evidence":shutdown})
        return _aux_result("auxiliary_active_persistence_unproven",commands=1+recovery["commands"],
            state="Intervention",fertilizer_debt=True,auxiliary_contained=True)
    return _aux_result("auxiliary_started",commands=1,state="Started",execution=active)


def emergency_off_auxiliary_execution(*, store, transport,
                                      reason="emergency_off", expected_device_id=None,
                                      expected_execution_id=None):
    """Drive one exact active auxiliary output to authoritative OFF.

    Emergency shutdown never grants ON authority and reuses the existing
    execution, OFF-attempt and containment rails. The complete canonical
    binding prevents injection, borehole or unrelated outputs from inheriting
    a Mixer's stop request.
    """
    expected_identity=(expected_device_id or EMERGENCY_OFF_AUXILIARY_DEVICE_ID)
    active = store("load_active_auxiliary", expected_identity)
    if not isinstance(active, dict):
        return _aux_result("auxiliary_emergency_off_no_active_execution")
    expected=get_device_contract(expected_identity)
    if (not expected or expected_identity not in {
            "FERTILIZER-MIXER-CH2","FERTILIZER-INJECTION-CH1"}
            or (expected_execution_id and active.get("execution_id") != expected_execution_id)
            or active.get("auxiliary_device_id") != expected_identity
            or active.get("device_id") != expected.get("device_id")
            or active.get("channel") != expected.get("channel")):
        return _aux_result("auxiliary_emergency_off_binding_mismatch",
            state="Intervention", fertilizer_debt=True)
    from modules.telemetry.rootline_command_acceptance import command_execution
    if command_execution(active):
        return _finish_command_auxiliary(active, store, bind_execution_transport(transport, active),
            now=datetime.now(timezone.utc), reason=reason)
    # Parent shutdown may arrive through a parent-bound transport. Attribute
    # the injector's proof to its own unresolved reserve, never the parent's.
    transport = bind_execution_transport(transport, active)
    recovery = _bounded_auxiliary_off(active, store, transport)
    shutdown = _read_auxiliary_output(active, transport)
    verified = (shutdown.get("authoritative") is True
                and shutdown.get("state") == "OFF")
    containment = {**active, "reason": str(reason or "emergency_off"),
        "shutdown_verified": verified, "shutdown_evidence": shutdown}
    store("contain_auxiliary_device", containment)
    if not verified:
        store("record_auxiliary_exception", {**containment,
            "fertilizer_debt": True})
    return _aux_result("auxiliary_emergency_off_verified" if verified
        else "auxiliary_emergency_off_unverified",
        commands=recovery["commands"], state="Intervention",
        fertilizer_debt=not verified, auxiliary_contained=True,
        shutdown_verified=verified, shutdown_evidence=shutdown,
        execution_id=active.get("execution_id"))


def _recover_auxiliary(active,store,transport,now,*,stop_for_energy=False,clock=None,stop_for_deadline=None):
    from modules.telemetry.rootline_command_acceptance import command_execution, command_stop_deadline
    if command_execution(active):
        if active.get("on_not_dispatched") is True:
            retired = store("retire_controller_not_sent", active)
            if isinstance(retired, dict) and retired.get("success") is True:
                return _aux_result("execution_not_dispatched", execution=retired["execution"],
                    writes_farm_data=retired.get("created") is True, automatic_on_retry=False)
        deadline = command_stop_deadline(active)
        reason = stop_for_deadline or ("energy_stop" if stop_for_energy else None)
        owner_stop = _owner_stop_context(store, active) if deadline and now + timedelta(seconds=5) < deadline else None
        if owner_stop:
            reason = "owner_requested_stop"
            active = {**active, "owner_stop_request_id": owner_stop["request_id"]}
        if active.get("manual_isolation_active") is True or active.get("manual_off_active") is True:
            reason = "manual_isolation"
        if active.get("state") == "Active" and reason is None:
            if (active.get("device_type") == "fertilizer_injection_valve"
                    and deadline is not None and now < deadline
                    and not _injection_parent_still_on(active, store, transport, now,
                        clock=clock, allow_deadline_stop=True)):
                reason = "irrigation_parent_lost"
            elif deadline is not None and now < deadline:
                return _aux_result("auxiliary_command_duty_active", execution=active)
        return _finish_command_auxiliary(active, store, transport, now=now,
            reason=str(reason or ("primary_deadline_reached" if active.get("state") == "Active"
                and deadline is not None and now >= deadline else "interrupted_start_or_invalid_deadline")))
    if active.get("on_not_dispatched") is True:
        return _retire_unsent_execution(active, store, transport)
    deadline=_timestamp(active.get("primary_stop_deadline"))
    claimed_at=_timestamp(active.get("claimed_at"))
    if (active.get("state") in {"claimed","claimed_recovery_required"} and claimed_at is not None
            and timedelta(0)<=now-claimed_at<=timedelta(seconds=ON_START_WINDOW_SECONDS)):
        return _aux_result("auxiliary_claim_in_progress",execution=active)
    if active.get("state") in {"claimed","claimed_recovery_required"} or deadline is None:
        recovery=_bounded_auxiliary_off(active,store,transport)
        shutdown=_read_auxiliary_output(active,transport)
        verified=shutdown.get("authoritative") is True and shutdown.get("state")=="OFF"
        store("contain_auxiliary_device",{**active,"reason":"restart_or_deadline_ambiguous",
            "shutdown_verified":verified,"shutdown_evidence":shutdown})
        return _aux_result("auxiliary_restart_contained",commands=recovery["commands"],
            state="Intervention",fertilizer_debt=True,auxiliary_contained=True)
    deadline_pause = bool(stop_for_deadline) and active.get("auxiliary_device_id") == "FERTILIZER-INJECTION-CH1"
    if active.get("device_type") == "fertilizer_injection_valve" and now < deadline and not deadline_pause:
        parent_on = _injection_parent_still_on(active, store, transport, now, clock=clock, routine_read=True)
        now = _aware((clock or (lambda: datetime.now(timezone.utc)))())
    else:
        parent_on = True
    if not parent_on and now < deadline:
        # A sibling mixer cannot hide a lost irrigation dependency. Stop only
        # this injector; its native deadline and the parent's OFF remain owned.
        return emergency_off_auxiliary_execution(store=store, transport=transport,
            reason="active_irrigation_dependency_lost",
            expected_device_id="FERTILIZER-INJECTION-CH1",
            expected_execution_id=active.get("execution_id"))
    energy_pause = stop_for_energy and active.get("device_type") == "fertilizer_mixer" and now < deadline
    if now<deadline and not energy_pause and not deadline_pause:
        return _aux_result("auxiliary_active",execution=active)
    off_requested_at = _aware((clock or (lambda: datetime.now(timezone.utc)))())
    recovery=_bounded_auxiliary_off(active,store,transport)
    shutdown=_read_auxiliary_output(active,transport)
    if shutdown.get("authoritative") is not True or shutdown.get("state")!="OFF":
        store("contain_auxiliary_device",{**active,"reason":"shutdown_unverified",
            "shutdown_verified":False,"shutdown_evidence":shutdown})
        store("record_auxiliary_exception",{**active,"reason":"shutdown_unverified",
            "fertilizer_debt":True})
        return _aux_result("auxiliary_shutdown_intervention_required",
            commands=recovery["commands"],state="Intervention",fertilizer_debt=True,
            auxiliary_contained=True)
    # OFF/readback may take seconds. Completion must use the actual later clock.
    now = _aware((clock or (lambda: datetime.now(timezone.utc)))())
    physical = store("load_auxiliary_physical_outcome", active["execution_id"])
    injection = active.get("auxiliary_device_id") == "FERTILIZER-INJECTION-CH1"
    from modules.telemetry.rootline_irrigation_lifecycle import controller_readback_time
    start_at = controller_readback_time(active, "start_evidence", "ON")
    stopped_at = controller_readback_time({**active, "shutdown_evidence": shutdown},
        "shutdown_evidence", "OFF")
    contract = get_device_contract(active.get("auxiliary_device_id")) or {}
    control_verified = (active.get("device_id") == contract.get("device_id")
        and active.get("channel") == contract.get("channel")
        and start_at is not None and stopped_at is not None
        and claimed_at is not None and claimed_at <= start_at < deadline <= stopped_at <= now
        and active.get("on_attempts") == 1
        and 0 < int(active.get("maximum_duration_seconds") or 0)
            <= int(contract.get("native_fail_stop_seconds") or 0))
    observed_seconds = ((stopped_at-start_at).total_seconds()
        if start_at is not None and stopped_at is not None else None)
    # A late OFF is shutdown proof, not a completed bounded injector pulse.
    # This is an observed controller interval, never measured physical flow.
    if injection:
        control_verified = (control_verified and not deadline_pause
            and observed_seconds is not None
            and 0 < observed_seconds <= int(active.get("maximum_duration_seconds") or 0))
    stop_reason = (str(stop_for_deadline) if deadline_pause else
        "injection_duration_exceeded" if injection and observed_seconds is not None
            and observed_seconds > int(active.get("maximum_duration_seconds") or 0)
        else "control_timing_unproven" if injection and not control_verified else None)
    if injection:
        physical_verified = _injection_delivery_verified(active, physical, shutdown)
    else:
        physical_verified = False
    completed={**active,"state":"Completed","shutdown_verified":True,
        "shutdown_evidence":shutdown,"completed_at":now.isoformat(),
        "maximum_runtime_seconds":active["maximum_duration_seconds"],
        "verified_runtime_seconds":None,"physical_outcome":"Unknown",
        "nutrient_dose":"Unknown","concentration":"Unknown",
        "delivered_volume":"Unavailable",
        "control_completed": control_verified,
        "observed_control_seconds": observed_seconds,
        "off_requested_at": off_requested_at.isoformat(),
        "stop_deadline_lateness_seconds": max(0.0, (off_requested_at-deadline).total_seconds()),
        "control_stop_reason": stop_reason,
        "control_completion_proof": "authoritative_provider_on_then_off" if control_verified else None,
        "accounted_mixing_seconds": (int(active["maximum_duration_seconds"])
            if control_verified and not injection else 0),
        "physical_outcome_verified":physical_verified,
        "physical_outcome_evidence":({"proof":"provider_app_on_to_off",
            "start_evidence":active.get("start_evidence"),
            "shutdown_evidence":shutdown} if physical_verified and not injection
            else physical if physical_verified else None)}
    # The standing time programme completes from bound ON/OFF control evidence.
    # Physical flow remains a separate optional fact, never a pulse-count gate.
    completion_action = ("record_auxiliary_completed" if control_verified
        else "record_auxiliary_control_pulse_stopped")
    if not control_verified:
        completed.update({"state":"ControlPulseStopped",
            "delivery_state":"Unverified","fertilizer_delivery_verified":False,
            "completion_scope":"control_off_only","fertilizer_debt":True})
    elif injection:
        completed.update({"delivery_state":"Verified" if physical_verified else "Unmeasured",
            "fertilizer_delivery_verified":physical_verified,
            "completion_scope":"provider_canonical_control_pulse",
            "fertilizer_lifecycle_completed":False,
            "postflow_flush_required":True})
    if energy_pause:
        completed.update(energy_pause=True, fertilizer_debt=False,
            state="Paused", completion_scope="early_controller_off_budget_retained")
    recorded=store(completion_action,completed)
    if not isinstance(recorded,dict) or recorded.get("success") is not True:
        return _aux_result("auxiliary_completion_persistence_unproven",
            commands=recovery["commands"],state="Intervention",fertilizer_debt=True)
    if not control_verified:
        if energy_pause:
            return _aux_result("mixing_paused_for_energy", commands=recovery["commands"],
                state="Paused", execution=completed)
        return _aux_result("auxiliary_control_pulse_off_verified",
            commands=recovery["commands"],state="Intervention",fertilizer_debt=True,
            execution=completed,physical_delivery_verified=False)
    return _aux_result("auxiliary_injection_control_completed" if injection
        else "auxiliary_completed",commands=recovery["commands"],
        state="Completed",execution=completed,
        physical_delivery_verified=physical_verified)



def _injection_parent_still_on(active, store, transport, now, *, clock=None, routine_read=False, allow_deadline_stop=False):
    try:
        parent = store("load_active", None)
        if (not isinstance(parent, dict) or parent.get("state") != "Active"
                or parent.get("manual_isolation_active") is True or parent.get("manual_off_active") is True
                or parent.get("execution_id") != active.get("zone_execution_id")
                or any(parent.get(key) != active.get(key)
                       for key in ("job_id", "job_sha256", "segment_identity", "zone_id"))):
            return False
        deadline = _timestamp(parent.get("primary_stop_deadline"))
        if deadline is None or deadline <= now:
            return False
        binding = _output_binding(parent)
        if (parent.get("device_id") != binding["device_id"]
                or type(parent.get("channel")) is not int
                or parent["channel"] != binding["channel"]):
            return False
        from modules.telemetry.rootline_command_acceptance import command_stop_deadline
        own_deadline = command_stop_deadline(active)
        claimed = _timestamp(active.get("claimed_at"))
        read_deadline = min(deadline, own_deadline) if own_deadline else deadline
        if active.get("state") == "claimed" and claimed:
            read_deadline = min(read_deadline, claimed+timedelta(seconds=ON_START_WINDOW_SECONDS))
        from modules.telemetry.rootline_command_acceptance import command_execution, active_command
        if command_execution(active):
            if allow_deadline_stop:
                read_deadline = deadline
            return read_deadline > (_aware(clock()) if clock else now) and active_command(parent, now=now)
        bounded_transport = bind_execution_transport(transport, active, read_deadline=read_deadline)
        output = bounded_transport.read_output_state(device_id=binding["device_id"],
            channel=binding["channel"], **({"routine_read": True} if routine_read else {}))
        observed = _timestamp(output.get("retrieved_at"))
        checked_at = _aware(clock()) if clock else now
        from modules.telemetry.rootline_ifttt_transport import irrigation_dependency_verified
        return (read_deadline > checked_at and observed is not None
            and irrigation_dependency_verified(output, device_id=binding["device_id"],
                channel=binding["channel"], now=checked_at))
    except Exception:
        return False


def _injection_delivery_verified(active, physical, shutdown):
    """Require evidence bound to this exact pulse before delivery completion."""
    if not isinstance(physical,dict):
        return False
    immutable=("execution_id","job_id","job_sha256","segment_identity",
        "zone_id","zone_execution_id","pulse_number")
    if any(physical.get(key)!=active.get(key) for key in immutable):
        return False
    return (shutdown.get("authoritative") is True and shutdown.get("state")=="OFF"
        and physical.get("canonical_pulse_recorded") is True
        and physical.get("provider_pulse_on_verified") is True
        and physical.get("provider_pulse_off_verified") is True
        and physical.get("physical_fertilizer_flow_verified") is True
        and physical.get("clean_water_preflow_verified") is True
        and bool(str(physical.get("evidence_id") or "").strip()))


def _recover_auxiliary_startup_hold(containment, artifact, store, transport):
    """Retire only the exact ambiguous startup; never reuse this eligibility for ON."""
    held = containment.get("evidence") or {}
    identity = artifact["auxiliary_device_id"]
    contract = get_device_contract(identity) or {}
    if (not isinstance(held, dict) or held.get("auxiliary_device_id") != identity
            or any(held.get(key) != contract.get(key) for key in ("device_id", "channel", "device_type"))
            or type(held.get("channel")) is not int or not held.get("execution_id")
            or not held.get("event_id") or held.get("reason") != "restart_or_deadline_ambiguous"
            or held.get("shutdown_verified") is not True):
        return _aux_result("auxiliary_device_contained", fertilizer_debt=True, auxiliary_contained=True)
    try:
        from modules.telemetry.rootline_cycle_budget import remaining_seconds
        remaining_seconds(minimum=8)
        bound = bind_execution_transport(transport, held)
        payload = {"execution_id": held["execution_id"], "auxiliary_device_id": identity,
            "containment_event_id": held["event_id"],
            "read_final_off": lambda: bound.read_output_state(
                device_id=held["device_id"], channel=held["channel"])}
        from modules.telemetry.rootline_command_acceptance import enabled
        if enabled():
            payload["recover_command_off"] = lambda claim, binding: _bounded_auxiliary_off(
                claim, store, bind_execution_transport(transport, claim), startup_recovery=binding)
        prepare = getattr(bound, "prepare_no_send_off", None)
        if callable(prepare):
            payload["prepare_final_off"] = lambda binding: prepare(
                device_id=held["device_id"], channel=held["channel"], binding=binding)
        result = store("recover_auxiliary_startup_containment", payload)
    except Exception:
        result = None
    proven = (isinstance(result, dict) and result.get("success") is True
        and (result.get("execution") or {}).get("startup_aborted_verified") is True)
    return _aux_result("auxiliary_startup_aborted_reassess" if proven else "auxiliary_device_contained",
        commands=(result.get("hardware_commands", 0) if isinstance(result, dict) else 0),
        fertilizer_debt=True, auxiliary_contained=(result.get("auxiliary_contained") is not False
            if proven else True), writes_farm_data=(bool(result.get("created")) if proven else
            None if isinstance(result, dict) and result.get("effects_unknown") else False),
        next_action_owner="ROOTLINE", next_trigger="next_normal_current_eligibility",
        startup_aborted_verified=proven,
        **({key: result[key] for key in ("recovery_stage", "recovery_reason", "cleanup_status", "effects_unknown")
            if key in result} if isinstance(result, dict) else {}))


def _bounded_auxiliary_off(execution,store,transport, *, startup_recovery=None):
    from modules.telemetry.rootline_command_acceptance import command_execution
    if command_execution(execution) and startup_recovery is None:
        from modules.telemetry.rootline_controller_shutdown import bounded_off
        return bounded_off(execution, store, transport)
    commands=0; outcomes=[]
    prior=store("load_auxiliary_off_attempts",execution["execution_id"]) or []
    from modules.telemetry.rootline_command_acceptance import command_execution, accepted
    if command_execution(execution) or startup_recovery is not None:
        receipts = [row.get("outcome") for row in prior if isinstance(row, dict)
            and accepted(row.get("outcome"), execution, "OFF")]
        if receipts:
            return {"commands": 0, "outcomes": receipts}
    used={int(row.get("attempt") or 0) for row in prior if isinstance(row,dict)}
    for attempt in range(1,MAX_OFF_ATTEMPTS+1):
        if attempt in used: continue
        def dispatch():
            return transport.set_state(device_id=execution["device_id"],channel=execution["channel"],
                state="OFF",idempotency_key=f"{execution['execution_id']}:OFF:{attempt}")
        outcome=store("dispatch_auxiliary_off_edge",{"execution_id":execution["execution_id"],
            "attempt":attempt,"dispatch":dispatch,
            **({"startup_recovery": startup_recovery} if startup_recovery is not None else {})})
        if not isinstance(outcome,dict): continue
        commands+=int(outcome.get("provider_command_attempted") is True);outcomes.append(outcome)
        if outcome.get("accepted_unambiguous") is True: break
        if startup_recovery is not None:
            # One recovery invocation never races ahead to another worker's slot.
            # A later normal cycle may use the remaining slot after a durable
            # uncertain outcome; an absent outcome remains held.
            break
    return {"commands":commands,"outcomes":outcomes}


def _read_auxiliary_output(execution,transport):
    try:return transport.read_output_state(device_id=execution["device_id"],
        channel=execution["channel"])
    except Exception:return {"authoritative":False,"state":"Unknown"}


def _aux_result(status,*,commands=0,state=None,fertilizer_debt=False,
                auxiliary_contained=False,**extra):
    return {"success":state != "Intervention","status":status,"hardware_commands":commands,
        "writes_farm_data": commands > 0,
        "notification_state":state,"fertilizer_debt":fertilizer_debt,
        "auxiliary_contained":auxiliary_contained,"irrigation_may_continue":True,
        "irrigation_shutdown_authority_unchanged":True,"borehole_authority":False,
        "channels_3_4_authority":False,"automatic_on_retry":False,**extra}


def _recover_or_observe(active, store, transport, notify, outcome_reader, now, *,
                        clock=None, active_weather_revalidator=None):
    clock = clock or (lambda: datetime.now(timezone.utc))
    from modules.telemetry.rootline_command_acceptance import command_execution
    if command_execution(active):
        return _recover_command_irrigation(active, store, transport, notify, now,
            clock=clock, weather_reader=active_weather_revalidator)
    if active.get("on_not_dispatched") is True:
        return _retire_unsent_execution(active, store, transport)
    if (active.get("state") in {"claimed", "claimed_recovery_required"}
            or (active.get("state") == "stopping" and active.get("reason") == "restart_after_pre_on_claim")):
        barrier=store("mark_stopping",{**active,"state":"stopping",
            "reason":"restart_after_pre_on_claim"})
        if isinstance(barrier, dict) and barrier.get("status") == "parent_already_terminal":
            return _result("active_execution_already_terminal", commands=0, messages=0)
        if not isinstance(barrier,dict) or barrier.get("success") is not True:
            return _stopping_barrier_hold(active,store,notify)
        store("contain_zone", {**active, "state": "ambiguous",
              "shutdown_verified": False, "reason": "restart_after_pre_on_claim"})
        auxiliary_stop = _stop_bound_injection(active,store,transport)
        blocked = _hold_parent_flow_if_injector_off_unverified(
            active,auxiliary_stop,store,transport,notify,now,
            "restart_after_pre_on_claim")
        if blocked:
            return blocked
        recovery = _bounded_off(active, store, transport)
        try:
            shutdown = transport.read_output_state(device_id=_output_binding(active)["device_id"], channel=active["channel"])
        except Exception:
            shutdown = {"authoritative": False, "state": "Unknown"}
        verified = shutdown.get("authoritative") is True and shutdown.get("state") == "OFF"
        store("record_claim_recovery", {**active, "shutdown_verified": verified,
              "shutdown_evidence": shutdown})
        delivery = _notify(notify, store, "Intervention", {**active,
            "reason": "interrupted_start_contained", "shutdown_verified": verified})
        return _result("interrupted_start_contained" if verified else "interrupted_start_shutdown_unverified",
                       commands=recovery["commands"]+auxiliary_stop["hardware_commands"], messages=delivery["confirmed"],
                       notification=delivery)
    primary_deadline = _timestamp(active.get("primary_stop_deadline"))
    native_deadline = _timestamp(active.get("native_fail_stop_deadline"))
    scheduled = scheduled_execution(active)
    claimed = _timestamp(active.get("claimed_at"))
    planned = active.get("planned_runtime_seconds")
    valid_timed_deadline = (claimed is not None and type(planned) is int
        and 0 < planned <= MAX_IRRIGATION_SECONDS
        and primary_deadline == claimed + timedelta(seconds=planned))
    if (not valid_timed_deadline if scheduled else
            primary_deadline is None or native_deadline is None or primary_deadline > native_deadline):
        barrier=store("mark_stopping",{**active,"state":"stopping",
            "reason":"fail_stop_deadline_missing"})
        if isinstance(barrier, dict) and barrier.get("status") == "parent_already_terminal":
            return _result("active_execution_already_terminal", commands=0, messages=0)
        if not isinstance(barrier,dict) or barrier.get("success") is not True:
            return _stopping_barrier_hold(active,store,notify)
        auxiliary_stop = _stop_bound_injection(active,store,transport)
        blocked = _hold_parent_flow_if_injector_off_unverified(
            active,auxiliary_stop,store,transport,notify,now,
            "fail_stop_deadline_missing")
        if blocked:
            return blocked
        recovery = _bounded_off(active, store, transport)
        delivery = _notify(notify, store, "Intervention", {**active,
            "reason": "fail_stop_deadline_missing", "recovery": recovery})
        return _result("active_segment_contained", commands=recovery["commands"]+
                       auxiliary_stop["hardware_commands"],
                       messages=delivery["confirmed"], notification=delivery)
    # A persisted stop is sticky, including before the original deadline.
    # Due/recovery paths never wait for optional weather IO.
    weather = active.get("weather_stop_evidence")
    observed_shutdown = None
    if scheduled and now < primary_deadline and active.get("state") != "stopping":
        read_started = _aware(clock())
        try:
            from modules.telemetry.rootline_ewelink_request_budget import routine_execution_observation
            with routine_execution_observation(active):
                observed = transport.read_output_state(device_id=active["device_id"], channel=active["channel"])
        except Exception:
            observed = {}
        now = _aware(clock())
        observed_at = _timestamp(observed.get("retrieved_at"))
        if (observed.get("authoritative") is True and observed.get("state") == "OFF"
                and observed.get("device_id") == active["device_id"]
                and observed.get("channel") == active["channel"] and observed.get("evidence_id")
                and observed_at is not None and read_started <= observed_at <= now
                and observed_at < primary_deadline):
            observed_shutdown = observed
            weather = {"contract_version": "rootline_active_control_stop.v1",
                "stop_required": True, "reason": "external_off_observed",
                "assessed_at": now.isoformat(), "read_started_at": read_started.isoformat(),
                "provider_output_evidence": observed}
            weather["evidence_sha256"] = _digest(weather)
            active = {**active, "stop_requested_at": read_started.isoformat()}
    if now < primary_deadline and active.get("state") != "stopping" and observed_shutdown is None:
        if active_weather_revalidator is None:
            return _result("active_segment_owned", commands=0, messages=0, execution=active)
        read_started = _aware(clock())
        try:
            decision = active_weather_revalidator(active)
        except Exception:
            decision = None
        now = _aware(clock())
        valid = (isinstance(decision, dict)
            and decision.get("contract_version") == "rootline_active_weather.v1"
            and decision.get("evidence_sha256") == _digest({key:value for key,value in decision.items()
                if key != "evidence_sha256"}))
        # An unavailable observation does not cancel an already owned timed run.
        # Its durable OFF deadline remains binding, including when this read crosses it.
        if (active.get("stop_mode") == "scheduled" and not valid
                and now < primary_deadline):
            return _result("active_segment_owned", commands=0, messages=0,
                execution=active, weather_observation="unavailable", reobserve=True)
        if valid and decision.get("stop_required") is False:
            if now < primary_deadline:
                return _result("active_segment_owned", commands=0, messages=0, execution=active)
        elif (now < primary_deadline or read_started < primary_deadline) and not (
                active.get("stop_mode") == "scheduled" and not valid):
            if valid and decision.get("stop_required") is True:
                weather = decision
            else:
                weather = {"contract_version": "rootline_active_weather.v1", "stop_required": True,
                    "reason": "active_weather_unavailable", "assessed_at": now.isoformat(),
                    "read_started_at": read_started.isoformat()}
                weather["evidence_sha256"] = _digest(weather)
    stop_reason = (active.get("reason") if active.get("state") == "stopping" else
        weather.get("reason") if isinstance(weather, dict) else "primary_deadline_reached")
    stopping = {**active, "state": "stopping", "reason": stop_reason}
    if isinstance(weather, dict):
        stopping.update(weather_stop_evidence=weather,
            stop_requested_at=active.get("stop_requested_at") or now.isoformat())
    barrier = store("mark_stopping", stopping)
    if isinstance(barrier, dict) and barrier.get("status") == "parent_already_terminal":
        return _result("active_execution_already_terminal", commands=0, messages=0)
    if not isinstance(barrier,dict) or barrier.get("success") is not True:
        return _stopping_barrier_hold(active,store,notify)
    # The locked store may return a stop committed by another worker first.
    committed = barrier.get("execution")
    if isinstance(committed, dict):
        stopping = committed
    weather = stopping.get("weather_stop_evidence")
    if (observed_shutdown is not None and (not isinstance(weather, dict)
            or weather.get("provider_output_evidence") != observed_shutdown)):
        observed_shutdown = None
    stop_reason = stopping.get("reason")
    if isinstance(weather, dict):
        active = stopping
    elif isinstance(barrier.get("active_execution"), dict):
        active = barrier["active_execution"]
    auxiliary_stop = _stop_bound_injection(active,store,transport)
    blocked = _hold_parent_flow_if_injector_off_unverified(
        active,auxiliary_stop,store,transport,notify,now,stop_reason)
    if blocked:
        return blocked
    recovery = {"commands": 0} if observed_shutdown is not None else _bounded_off(active, store, transport)
    shutdown = observed_shutdown or transport.read_output_state(device_id=_output_binding(active)["device_id"], channel=active["channel"])
    if shutdown.get("state") != "OFF" or shutdown.get("authoritative") is not True:
        store("contain_zone", {**active, "state": "ambiguous", "shutdown_verified": False})
        delivery = _notify(notify, store, "Intervention", {**active,
            "reason": "shutdown_unverified"})
        return _result("shutdown_unverified", commands=recovery["commands"]+
                       auxiliary_stop["hardware_commands"],
                       messages=delivery["confirmed"], notification=delivery)
    shutdown_at = _timestamp(shutdown.get("retrieved_at"))
    completion_now = (_aware(clock()) if scheduled else
        max(now, shutdown_at) if shutdown_at is not None else now)
    if isinstance(weather, dict):
        # Never advance the independent clock using a provider timestamp.
        completion_now = _aware(clock())
        completed = _weather_stopped_execution(active, shutdown, completion_now)
        if not completed:
            store("contain_zone", {**active, "shutdown_verified": False,
                "reason": "weather_stop_shutdown_evidence_unproven"})
            delivery = _notify(notify, store, "Intervention", {**active,
                "reason": "weather_stop_shutdown_evidence_unproven", "shutdown_verified": False})
            return _result("shutdown_unverified", commands=recovery["commands"]+
                auxiliary_stop["hardware_commands"], messages=delivery["confirmed"],
                notification=delivery)
        objective = completed["objective_evidence"]
    else:
        objective = _canonical_outcome(
            outcome_reader(active["execution_id"]), active, shutdown, completion_now)
        if not objective:
            objective = _provider_bounded_outcome(active, shutdown, completion_now)
        completed = {**active, "state": "Completed", "shutdown_verified": True,
                     "objective_satisfied": objective.get("objective_satisfied") is True,
                     "objective_evidence": objective,
                     "shutdown_evidence": shutdown, "completed_at": completion_now.isoformat()}
    # Preserve the historical execution record shape for pre-job actions.  Job
    # lifecycle fields are authoritative only when the claimed action carried
    # the governed, persisted job identity and duration contract.
    if active.get("job_id") and not isinstance(weather, dict):
        completed["verified_runtime_seconds"] = int(
            (objective.get("verified_runtime_minutes") or 0) * 60)
        # Shutdown readback proves this segment OFF.  A later fresh controller
        # safety readback proves re-arm before another segment gains authority.
        completed["rearm_readback_off"] = False
        completed["cumulative_verified_runtime_seconds"] = int(
            active.get("cumulative_verified_runtime_seconds") or 0
        ) + completed["verified_runtime_seconds"]
        completed["job_completed"] = (
            completed["cumulative_verified_runtime_seconds"] >= int(
                active["governed_executable_duration_seconds"]))
    recorded = store("record_completed", completed)
    if not isinstance(recorded, dict) or recorded.get("success") is not True:
        from modules.telemetry.rootline_irrigation_job_contract import validate_weather_stopped_execution
        from modules.telemetry.rootline_irrigation_execution_store import _same_parent
        canonical = (recorded or {}).get("canonical_execution") if isinstance(recorded, dict) else None
        converged = (isinstance(weather, dict) and isinstance(canonical, dict)
            and recorded.get("status") == "canonical_weather_stop_already_committed"
            and canonical.get("action") == "record_completed"
            and validate_weather_stopped_execution(canonical)
            and _same_parent(stopping, canonical)
            and all(canonical.get(key) == stopping.get(key)
                for key in ("weather_stop_evidence", "stop_requested_at", "reason")))
        if converged:
            completed = canonical
        else:
            delivery = _notify(notify, store, "Intervention", {**completed,
                "reason": "canonical_completion_persistence_unproven"})
            return _result("completion_persistence_unproven", commands=recovery["commands"],
                           messages=delivery["confirmed"], execution=completed,
                           notification=delivery, writes_farm_data=False)
    lifecycle = ("Stopped" if isinstance(weather, dict) else
        "Completed" if completed["objective_satisfied"] else "Intervention")
    if lifecycle == "Intervention":
        completed["reason"] = "shutdown_verified_outcome_unconfirmed"
    delivery = _notify(notify, store, lifecycle, completed)
    return _result("segment_stopped_external_off" if isinstance(weather, dict) and weather.get("reason") == "external_off_observed" else
                   "segment_stopped_for_weather" if isinstance(weather, dict) else
                   "segment_completed" if completed["objective_satisfied"]
                   else "segment_stopped_outcome_unconfirmed",
                   commands=recovery["commands"]+auxiliary_stop["hardware_commands"],
                   messages=delivery["confirmed"], execution=completed,
                   notification=delivery, writes_farm_data=True,
                   auxiliary_shutdown_verified=auxiliary_stop.get("shutdown_verified"))


def _weather_stopped_execution(active, shutdown, now):
    """Record safe OFF and an observed interval, never unmeasured delivery."""
    from modules.telemetry.rootline_irrigation_job_contract import (
        WEATHER_STOP_CONTRACT, validate_weather_stopped_execution, weather_stop_digest,
        _stop_time,
    )
    start = active.get("start_evidence") or {}
    start = start if isinstance(start, dict) else {}
    started = _stop_time(start.get("retrieved_at") or start.get("observed_at"))
    stopped = _stop_time(shutdown.get("retrieved_at") or shutdown.get("observed_at"))
    claimed = _stop_time(active.get("claimed_at"))
    requested = _stop_time(active.get("stop_requested_at"))
    valid_start = (start.get("authoritative") is True and start.get("state") == "ON"
        and bool(start.get("evidence_id")) and None not in (claimed, started, requested)
        and all(key not in start or start[key] == active.get(key)
            for key in ("execution_id", "zone_id", "device_id", "channel"))
        and claimed <= started <= requested)
    prior = int(active.get("cumulative_verified_runtime_seconds") or 0)
    total = int(active.get("governed_executable_duration_seconds") or 0)
    completed = {**active, "state": "Stopped", "terminal_contract": (
        "rootline_irrigation_weather_stop.v2" if scheduled_execution(active) else WEATHER_STOP_CONTRACT),
        "shutdown_verified": True, "shutdown_evidence": shutdown,
        "completed_at": now.isoformat(), "objective_satisfied": False, "job_completed": False,
        "verified_runtime_seconds": 0, "cumulative_verified_runtime_seconds": prior,
        "remaining_seconds": max(0, total-prior) if active.get("job_id") else None,
        "rearm_readback_off": False,
        "objective_evidence": {"objective_satisfied": False, "verified_runtime_minutes": None,
            "physical_flow_confirmation": "Unavailable", "delivered_volume": "Unavailable"},
        "partial_observation": {
            "start_observed_at": started.isoformat() if valid_start else None,
            "off_observed_at": stopped.isoformat() if stopped else None,
            "observed_interval_seconds": (stopped-started).total_seconds()
                if valid_start and stopped is not None else None,
            "continuous_runtime_verified": False, "physical_delivery": "Unknown"},
        "next_action_owner": "ROOTLINE", "next_trigger": "normal_automatic_reassessment",
        "fertilizer_flush_completion": "Unproven"}
    completed["terminal_sha256"] = weather_stop_digest(completed)
    return completed if validate_weather_stopped_execution(completed) else {}


def _stop_bound_injection(parent,store,transport):
    auxiliary=store("load_active_auxiliary","FERTILIZER-INJECTION-CH1")
    if (not isinstance(auxiliary,dict)
            or auxiliary.get("auxiliary_device_id")!="FERTILIZER-INJECTION-CH1"):
        return _aux_result("no_bound_injection")
    bindings=("job_id","job_sha256","segment_identity","zone_id")
    mismatch=any(auxiliary.get(key)!=parent.get(key) for key in bindings)
    result=emergency_off_auxiliary_execution(store=store,transport=transport,
        reason=("parent_binding_mismatch" if mismatch else "parent_irrigation_stopping"),
        expected_device_id="FERTILIZER-INJECTION-CH1")
    return {**result,"parent_binding_mismatch":mismatch}


def _hold_parent_flow_if_injector_off_unverified(parent,auxiliary_stop,store,
                                                  transport,notify,now,stop_reason):
    """Withhold parent OFF without confusing that command fact with water flow."""
    status=str((auxiliary_stop or {}).get("status") or "")
    if status in {"no_bound_injection","auxiliary_emergency_off_no_active_execution"}:
        return None
    if (auxiliary_stop.get("shutdown_verified") is True
            and status=="auxiliary_emergency_off_verified"):
        return None
    if scheduled_execution(parent):
        # The injector's existing unresolved-OFF record remains open. Never turn
        # its read failure into an indefinite extension of the parent's duty.
        return None
    native_deadline=_timestamp(parent.get("native_fail_stop_deadline"))
    deadline_phase=("unknown" if native_deadline is None else
        "before" if now<native_deadline else "at_or_after")
    try:
        parent_output=transport.read_output_state(
            device_id=_output_binding(parent)["device_id"],channel=parent["channel"])
    except Exception:
        parent_output={"authoritative":False,"state":"Unknown"}
    parent_state=str(parent_output.get("state") or "Unknown")
    parent_authoritative=(parent_output.get("authoritative") is True
        and parent_state in {"ON","OFF"})
    if deadline_phase=="at_or_after":
        conflict_status="injector_off_unverified_native_deadline_elapsed"
    elif not parent_authoritative:
        conflict_status="parent_output_unverified_injector_off_unverified"
    elif parent_state=="OFF":
        conflict_status="parent_off_observed_injector_off_unverified"
    else:
        conflict_status="parent_off_withheld_injector_off_unverified"
    conflict={**parent,"state":"stopping","reason":
        conflict_status,
        "parent_stop_reason":stop_reason,"shutdown_verified":False,
        "parent_shutdown_aborted":True,"parent_off_command_withheld":True,
        "parent_output_authoritative":parent_authoritative,
        "parent_output_state":parent_state if parent_authoritative else "Unknown",
        "parent_output_evidence":parent_output,
        "irrigation_flow_state":"Unknown","irrigation_flow_retained":None,
        "safety_conflict_owner":"rootline_irrigation_coordinator",
        "automatic_continuation":("urgent_reverify_injector_and_parent_final_states"
            if deadline_phase=="at_or_after" or
            (parent_authoritative and parent_state=="OFF") else
            "reload_stopping_execution_and_reverify_injector_off"),
        "conflict_observed_at":now.isoformat(),
        "conflict_deadline":parent.get("native_fail_stop_deadline"),
        "native_deadline_phase":deadline_phase,
        "urgent_intervention_required":(deadline_phase=="at_or_after" or
            (parent_authoritative and parent_state=="OFF")),
        "parent_binding_mismatch":auxiliary_stop.get("parent_binding_mismatch") is True,
        "injector_stop_status":status,
        "injector_shutdown_evidence":auxiliary_stop.get("shutdown_evidence")}
    store("contain_zone",conflict)
    delivery=_notify(notify,store,"Intervention",conflict)
    return _result(conflict_status,
        commands=int(auxiliary_stop.get("hardware_commands") or 0),
        messages=delivery["confirmed"],notification=delivery,execution=conflict,
        writes_farm_data=False,degraded=True,irrigation_flow_retained=None,
        irrigation_flow_state="Unknown",parent_output_state=conflict["parent_output_state"],
        parent_output_authoritative=parent_authoritative,
        parent_off_command_withheld=True,parent_shutdown_aborted=True,
        native_deadline_phase=deadline_phase,
        urgent_intervention_required=conflict["urgent_intervention_required"],
        parent_binding_mismatch=conflict["parent_binding_mismatch"])


def _stopping_barrier_hold(active,store,notify):
    delivery=_notify(notify,store,"Intervention",{**active,
        "reason":"canonical_stopping_barrier_unproven",
        "owner_action_required":False})
    return _result("canonical_stopping_barrier_unproven",commands=0,
        messages=delivery["confirmed"],notification=delivery,
        execution=active,writes_farm_data=False,degraded=True)


def _retire_unsent_execution(execution, store, transport, *, defer_proof=None):
    from modules.telemetry.rootline_command_acceptance import command_execution
    if command_execution(execution):
        retired = store("retire_controller_not_sent", execution)
        if isinstance(retired, dict) and retired.get("success") is True:
            return {"success": True, "status": "execution_not_dispatched", "hardware_commands": 0,
                "telegram_messages": 0, "execution": retired["execution"], "provider_command_attempted": False,
                "automatic_on_retry": False, "writes_farm_data": retired.get("created") is True}
    device = execution.get("device_id") or "1002851416"
    channel = execution.get("channel") or 1
    if execution.get("auxiliary_device_id") in {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}:
        commands = _bounded_auxiliary_off(execution, store, transport)["commands"]
    elif device == "1002851416":
        from modules.telemetry.rootline_borehole_commissioning import _stop_borehole
        commands = _stop_borehole(execution, store, transport)
    else:
        commands = _bounded_off(execution, store, transport)["commands"]
    if (callable(defer_proof) and device == "1002851416" and type(channel) is int
            and channel == 1 and execution.get("on_not_dispatched") is True):
        # Only optional retirement proof moves. Its bounded OFF duty above is
        # complete, and this callback grants neither terminal nor ON authority.
        defer_proof(deepcopy(execution))
        return {"success": True, "status": "no_send_off_proof_pending",
            "no_send_stage": "deferred_proof", "no_send_reason": "after_bc_admission",
            "hardware_commands": commands, "telegram_messages": 0,
            "writes_farm_data": False, "notify_owner": False, "owner_action_required": False,
            "execution": execution, "provider_command_attempted": False, "automatic_on_retry": False}
    return _prove_unsent_execution(execution, store, transport, commands=commands)


def _prove_unsent_execution(execution, store, transport, *, commands=0):
    """Optional proof only; the store revalidates the exact canonical preimage."""
    device = execution.get("device_id") or "1002851416"
    channel = execution.get("channel") or 1
    def read():
        return transport.read_output_state(device_id=device, channel=channel)
    payload = {**execution, "read_final_off": read}
    prepare = getattr(transport, "prepare_no_send_off", None)
    if callable(prepare):
        payload["prepare_final_off"] = lambda binding: prepare(
            device_id=device, channel=channel, binding=binding)
    result = store("retire_not_dispatched_execution", payload)
    proven = (isinstance(result, dict) and result.get("success") is True
        and (result.get("execution") or {}).get("not_dispatched_verified") is True)
    return {"success": True, "status": "execution_not_dispatched" if proven else "no_send_off_proof_pending",
        "hardware_commands": commands, "telegram_messages": 0,
        "writes_farm_data": (None if isinstance(result, dict) and result.get("effects_unknown")
            else bool(proven and result.get("created"))),
        "notify_owner": False, "owner_action_required": False, "execution": execution,
        "provider_command_attempted": False, "automatic_on_retry": False,
        **({key: result[key] for key in ("no_send_stage", "no_send_reason", "error_type", "cleanup_status", "effects_unknown")
            if key in result} if isinstance(result, dict) else {})}


def _bounded_off(execution, store, transport):
    from modules.telemetry.rootline_command_acceptance import command_execution
    if command_execution(execution):
        from modules.telemetry.rootline_controller_shutdown import bounded_off
        return bounded_off(execution, store, transport)
    commands = 0; outcomes = []
    prior = store("load_off_attempts", execution["execution_id"]) or []
    from modules.telemetry.rootline_command_acceptance import command_execution, accepted
    if command_execution(execution):
        receipts = [row.get("outcome") for row in prior if isinstance(row, dict)
            and accepted(row.get("outcome"), execution, "OFF")]
        if receipts:
            return {"commands": 0, "outcomes": receipts}
    used = {int(item.get("attempt")) for item in prior if isinstance(item, dict)
            and str(item.get("attempt") or "").isdigit()}
    for attempt in range(1, MAX_OFF_ATTEMPTS + 1):
        if attempt in used:
            continue
        if command_execution(execution):
            def dispatch():
                return transport.set_state(device_id=_output_binding(execution)["device_id"], channel=execution["channel"],
                    state="OFF", idempotency_key=f"{execution['execution_id']}:OFF:{attempt}")
            result = store("dispatch_irrigation_off_edge", {**execution, "attempt": attempt, "dispatch": dispatch})
            outcome = result.get("outcome") if isinstance(result, dict) else None
            if isinstance(outcome, dict):
                outcomes.append(outcome)
            commands += int(isinstance(result, dict) and result.get("provider_command_attempted") is True)
            if accepted(outcome, execution, "OFF"):
                break
            continue
        claim = store("claim_off_attempt", {"execution_id": execution["execution_id"],
                      "attempt": attempt, "idempotency_key": f"{execution['execution_id']}:OFF:{attempt}"})
        if not isinstance(claim, dict) or claim.get("created") is not True:
            continue
        outcome = transport.set_state(device_id=_output_binding(execution)["device_id"], channel=execution["channel"],
                                      state="OFF",
                                      idempotency_key=f"{execution['execution_id']}:OFF:{attempt}")
        commands += 1; outcomes.append(outcome)
        store("record_off_outcome", {"execution_id": execution["execution_id"],
              "attempt": attempt, "outcome": outcome})
        if outcome.get("accepted_unambiguous") is True:
            break
    return {"commands": commands, "outcomes": outcomes}


def _finish_command_auxiliary(active, store, transport, *, now, reason):
    from modules.telemetry.rootline_command_acceptance import accepted, terminal, command_confirmed
    recovery = _bounded_auxiliary_off(active, store, transport)
    off = next((row for row in recovery["outcomes"] if command_confirmed(row, active, "OFF")), None)
    if off is None:
        store("contain_auxiliary_device", {**active, "reason": "off_command_failed_or_unknown",
            "shutdown_verified": False, "command_duty_closed": False})
        return _aux_result("auxiliary_off_command_unknown", commands=recovery["commands"],
            state="Intervention", execution=active, effects_unknown=True)
    completed = terminal(active, off, now=now, reason=reason)
    from modules.telemetry.rootline_command_acceptance import injector_target_binding, injector_target_timing
    target = injector_target_binding(active)
    deadline = _timestamp(target["target_off_at"] if target else active.get("primary_stop_deadline"))
    complete = (command_confirmed(active.get("command_on_receipt"), active, "ON")
        and deadline is not None and reason == "primary_deadline_reached"
        and (target is not None if active.get("injector_timing_contract") else True)
        and _timestamp(off.get("command_attempted_at") if target else off.get("accepted_at")) >= deadline)
    timing = injector_target_timing(active, off)
    if timing is not None:
        completed["injector_command_timing"] = timing
    completed.update(command_program_completed=complete, control_completed=False,
        physical_outcome="Unknown", fertilizer_delivery_verified=False,
        accounted_mixing_seconds=0, command_accounted_mixing_seconds=(
            int(active.get("maximum_duration_seconds") or 0) if complete else completed["commanded_runtime_seconds"]))
    recorded = store("record_auxiliary_completed", completed)
    if not isinstance(recorded, dict) or recorded.get("success") is not True:
        return _aux_result("auxiliary_command_completion_persistence_unproven", commands=recovery["commands"],
            state="Intervention", execution=active)
    return _aux_result("auxiliary_off_command_accepted", commands=recovery["commands"],
        state="Completed", execution=completed, command_duty_closed=True, shutdown_verified=False)


def _recover_command_irrigation(active, store, transport, notify, now, *, clock=None, weather_reader=None, reason=None):
    from modules.telemetry.rootline_command_acceptance import accepted, terminal
    from modules.telemetry.rootline_camp_confirmation import confirmation, confirmed, report_after_command
    clock = clock or (lambda: datetime.now(timezone.utc))
    confirmation_messages = 0
    deadline = _timestamp(active.get("primary_stop_deadline"))
    claimed = _timestamp(active.get("claimed_at"))
    duration = active.get("planned_runtime_seconds")
    valid_deadline = (claimed is not None and type(duration) is int and 0 < duration <= MAX_IRRIGATION_SECONDS
        and deadline == claimed + timedelta(seconds=duration))
    reason = reason or (active.get("reason") if active.get("state") == "stopping" else None)
    owner_stop = _owner_stop_context(store, active) if deadline and now + timedelta(seconds=5) < deadline else None
    if owner_stop:
        reason = "owner_requested_stop"
        active = {**active, "owner_stop_request_id": owner_stop["request_id"]}
    if reason is None and active.get("state") == "Active" and valid_deadline and now < deadline:
        # This is an optional report read, never another ON. Its absence cannot
        # erase a prior confirmation or extend the original shutdown deadline.
        from modules.telemetry.rootline_owned_deadlines import check_owned_deadline
        check_owned_deadline()
        try:
            from modules.telemetry.rootline_ewelink_request_budget import routine_execution_observation
            with routine_execution_observation(active):
                observation = transport.read_output_state(device_id=active["device_id"], channel=active["channel"])
        except Exception:
            observation = {}
        check_owned_deadline()
        now = _aware(clock())
        report = report_after_command(active, observation, now=now)
        prior_confirmation = active.get("controller_confirmation") or {}
        confirmation_at = _timestamp(prior_confirmation.get("controller_acceptance", {}).get("responded_at")
            or prior_confirmation.get("reported_confirmation", {}).get("reported_at")
            or prior_confirmation.get("report", {}).get("reported_at"))
        if report and report["state"] == "OFF" and (confirmation_at is None or _timestamp(report["reported_at"]) > confirmation_at):
            active = {**active, "controller_contradiction": report}
            reason = "controller_reported_off"
        elif not confirmed(active) and now < deadline:
            proof = confirmation(active, observation, now=now)
            if proof:
                saved = store("confirm_irrigation_controller", {**active, "controller_confirmation": proof})
                if not isinstance(saved, dict) or saved.get("success") is not True:
                    return _result("controller_confirmation_persistence_pending", commands=0, messages=0, execution=active)
                active = saved.get("execution") or {**active, "controller_confirmation": proof}
                confirmation_messages = _notify(notify, store, "Started", active)["confirmed"]
    if reason is None and active.get("state") == "Active" and valid_deadline and now < deadline:
        weather = None
        if callable(weather_reader):
            try:
                weather = weather_reader(active)
            except Exception:
                pass
        now = _aware(clock())
        if (isinstance(weather, dict) and weather.get("contract_version") == "rootline_active_weather.v1"
                and weather.get("evidence_sha256") == _digest({k:v for k,v in weather.items() if k != "evidence_sha256"})
                and weather.get("stop_required") is True):
            reason = weather.get("reason") or "weather_stop"
            active = {**active, "command_stop_weather_evidence": weather}
        elif now < deadline:
            return _result("irrigation_command_duty_active" if confirmed(active) else "irrigation_controller_confirmation_pending",
                commands=0, messages=confirmation_messages, execution=active)
    reason = reason or ("primary_deadline_reached" if valid_deadline and now >= deadline else "interrupted_start_or_invalid_deadline")
    stopping = {**active, "state": "stopping", "reason": reason}
    barrier = store("mark_stopping", stopping)
    if isinstance(barrier, dict) and barrier.get("status") == "parent_already_terminal":
        return _result("active_execution_already_terminal", commands=0, messages=0)
    if not isinstance(barrier, dict) or barrier.get("success") is not True:
        return _stopping_barrier_hold(active, store, notify)
    if isinstance(barrier.get("execution"), dict):
        # A concurrent earlier stop owns the immutable reason and report.
        active = barrier["execution"]
        reason = active.get("reason") or reason
    auxiliary = _stop_bound_injection(active, store, transport)
    recovery = _bounded_off(active, store, transport)
    off = next((row for row in recovery["outcomes"] if accepted(row, active, "OFF")), None)
    commands = recovery["commands"] + auxiliary.get("hardware_commands", 0)
    if off is None:
        store("contain_zone", {**stopping, "shutdown_verified": False, "command_duty_closed": False,
            "reason": "off_command_failed_or_unknown"})
        delivery = _notify(notify, store, "Intervention", {**stopping, "reason": "off_command_failed_or_unknown"})
        return _result("irrigation_off_command_unknown", commands=commands, messages=delivery["confirmed"],
            execution=stopping, effects_unknown=True, notification=delivery)
    completed = terminal(active, off, now=_aware(clock()), reason=reason)
    completed.update(command_program_completed=bool(valid_deadline and _timestamp(off.get("accepted_at")) >= deadline
        and reason == "primary_deadline_reached" and confirmed(active)
        and accepted(active.get("command_on_receipt"), active, "ON")),
        job_completed=False, cumulative_verified_runtime_seconds=int(active.get("cumulative_verified_runtime_seconds") or 0))
    completed["command_job_completed"] = (completed["command_program_completed"]
        and active.get("expected_segment_count") == active.get("segment_number") == 1
        and active.get("governed_executable_duration_seconds") == duration)
    recorded = store("record_completed", completed)
    if not isinstance(recorded, dict) or recorded.get("success") is not True:
        return _result("command_completion_persistence_unproven", commands=commands, messages=0, execution=active)
    if isinstance(recorded.get("canonical_execution"), dict):
        completed = recorded["canonical_execution"]
    delivery = _notify(notify, store, "Completed" if completed["command_program_completed"] else "Interrupted", completed)
    return _result("irrigation_off_command_accepted", commands=commands, messages=confirmation_messages+delivery["confirmed"],
        execution=completed, notification=delivery, command_duty_closed=True, shutdown_verified=False)


def _degraded_hold(*, consumption_unknown=False):
    return _result("execution_store_degraded_hold", commands=0, messages=0,
        autonomous_on_enabled=False, durable_execution_truth_loaded=False,
        current_segment_consumed=None if consumption_unknown else False,
        segment_consumption_proven=not consumption_unknown, degraded=True)


def _owner_stop_context(store, active):
    # Failure of this optional intake read never abandons a known OFF deadline.
    try:
        request = store("load_owner_control_stop", active)
        return request if (isinstance(request, dict) and request.get("request_id")
            and (request.get("change") or {}).get("kind") == "stop"
            and ((request.get("change") or {}).get("changes") or {}).get("execution_id") == active.get("execution_id")) else None
    except Exception:
        return None


def _eligible(decision, decision_id, commissioning, now):
    if not isinstance(decision, dict) or not isinstance(commissioning, dict): return False
    supplied = decision.get("decision_sha256")
    canonical = {key: value for key, value in decision.items() if key != "decision_sha256"}
    zone = decision.get("zone_id")
    try:
        output = commissioned_irrigation_contract(zone)
    except ValueError:
        return False
    assessed = _timestamp(decision.get("assessed_at"))
    artifact = validate_execution_eligibility(decision.get("execution_eligibility"), now=now)
    scheduled = scheduled_execution(artifact)
    return (artifact is not None
            and decision.get("decision_id") == decision_id and supplied == _digest(canonical)
            and decision.get("decision") == "Run now"
            and decision.get("standing_authority") is True
            and decision.get("runtime_minutes") in range(1, 121 if scheduled else MAX_MINUTES + 1)
            and assessed is not None and timedelta(0) <= now - assessed <= timedelta(minutes=15)
            and commissioning.get("zone_id") == zone
            and commissioning.get("channel") == output["channel"]
            and (commissioning.get("authorized") is True if scheduled else commissioning.get("commissioned") is True)
            and decision.get("commissioning_id") == commissioning.get("commissioning_id")
            and decision.get("commissioning_generation") == commissioning.get("configuration_generation")
            and (scheduled or 0 < int(commissioning.get("native_inching_seconds") or 0) <= 3600)
            and artifact.get("execution_id") == decision.get("execution_id")
            and artifact.get("eligibility_id") == decision.get("eligibility_id")
            and artifact.get("plan_generation") == decision.get("evidence_generation")
            and artifact.get("maximum_duration_seconds") == decision.get("runtime_seconds")
            and artifact.get("channel") == output["channel"])


def _canonical_commissioning(packet, commissioning_id, now):
    if not isinstance(packet, dict) or packet.get("commissioning_id") != commissioning_id:
        return None
    if scheduled_execution(packet):
        output = get_device_contract(packet.get("zone_id"))
        if (not timed_control_enabled() or not output or output.get("collection") != "irrigation_zones"
                or packet.get("channel") != output["channel"]
                or packet.get("mapping_sha256") != output["contract_sha256"]
                or commissioning_id != "ROOTLINE-TIMED-MAPPING-" + output["contract_sha256"][:24].upper()):
            return None
        return {**packet, "authorized": True, "commissioned": False}
    baseline = packet.get("accepted_controller_baseline")
    if isinstance(baseline, dict):
        zone = str(packet.get("zone_id") or "")
        try:
            output = commissioned_irrigation_contract(zone)
        except ValueError:
            return None
        expected = (baseline.get("irrigation_commissioning_ids") or {}).get(zone)
        validated = validate_commissioned_baseline(baseline, device_id=output["device_id"],
            firmware=str(packet.get("firmware") or ""), observed_at=now)
        if (validated and expected == commissioning_id
                and packet.get("channel") == output["channel"]
                and int(packet.get("native_inching_seconds") or 0) in range(1, 3601)):
            return {"commissioning_id": expected, "zone_id": zone,
                    "channel": output["channel"], "commissioned": True,
                    "configuration_generation": baseline["configuration_generation"],
                    "native_inching_seconds": int(packet["native_inching_seconds"])}
        return None
    try:
        evidence = packet.get("evidence") or {}
        validated = validate_commissioning(str(evidence.get("zone_id") or ""), evidence, now=now)
    except Exception:
        return None
    if validated.get("commissioning_id") != commissioning_id:
        return None
    seconds = packet.get("native_inching_seconds")
    if str(evidence.get("zone_id") or "") == "A12345":
        if type(seconds) is not int or seconds != 3599:
            return None
    else:
        seconds = validated["native_fail_stop_minutes"] * 60
    return {**validated, "native_inching_seconds": seconds}


def _canonical_outcome(packet, execution, shutdown, now):
    if not isinstance(packet, dict): return {}
    supplied = packet.get("outcome_sha256")
    material = {key: value for key,value in packet.items() if key != "outcome_sha256"}
    observed = _timestamp(packet.get("observed_at"))
    claimed = _timestamp(execution.get("claimed_at"))
    primary_stop = _timestamp(execution.get("primary_stop_deadline"))
    if (packet.get("execution_id") != execution.get("execution_id")
            or supplied != _digest(material) or observed is None or claimed is None
            or primary_stop is None or observed < primary_stop or observed > now
            or packet.get("zone_id") != execution.get("zone_id")
            or packet.get("channel") != execution.get("channel")
            or packet.get("eligibility_id") != execution.get("eligibility_id")
            or packet.get("evidence_generation") != execution.get("evidence_generation")
            or packet.get("shutdown_evidence_id") != shutdown.get("evidence_id")
            or packet.get("actor") != "ROOTLINE_CANONICAL_OUTCOME"
            or packet.get("provenance") not in {"canonical_post_segment", "authenticated_owner_outcome"}):
        return {}
    return packet


def _provider_bounded_outcome(execution, shutdown, now):
    """Prove the bounded controller segment, never crop-water delivery.

    Provider-confirmed ON, an armed native deadline, coordinator ownership
    through that deadline, and provider-confirmed OFF after it support the
    control objective.  They do not prove flow, volume, or agronomic response.
    """
    start = execution.get("start_evidence") if isinstance(execution, dict) else None
    start = start if isinstance(start, dict) else {}
    claimed = _timestamp(execution.get("claimed_at"))
    started = _timestamp(start.get("retrieved_at"))
    stopped = _timestamp(shutdown.get("retrieved_at"))
    primary = _timestamp(execution.get("primary_stop_deadline"))
    native = _timestamp(execution.get("native_fail_stop_deadline"))
    runtime_seconds = int(execution.get("planned_runtime_seconds") or 0)
    scheduled = scheduled_execution(execution)
    if scheduled and any(start.get(key) != execution.get(key) or shutdown.get(key) != execution.get(key)
            for key in ("device_id", "channel")):
        return {}
    # A's explicit target may end before its fixed 3,599-second backup. Its
    # own primary deadline plus fresh exact ON/OFF proves only that controller
    # duration; the historical B/C completion rule remains unchanged.
    a_short_bound = (execution.get("zone_id") == "A12345"
        and execution.get("device_id") == "100204e9bc" and execution.get("channel") == 4
        and claimed is not None and primary is not None and native is not None
        and primary <= native == claimed + timedelta(seconds=3599)
        and start.get("device_id") == shutdown.get("device_id") == "100204e9bc"
        and start.get("channel") == shutdown.get("channel") == 4)
    if (execution.get("state") not in ({"Active", "stopping"} if scheduled else {"Active"}) or execution.get("on_attempts") != 1
            or start.get("authoritative") is not True or start.get("state") != "ON"
            or shutdown.get("authoritative") is not True or shutdown.get("state") != "OFF"
            or not start.get("evidence_id") or not shutdown.get("evidence_id")
            or None in {claimed, started, stopped, primary}
            or (not scheduled and native is None)
            or not 0 < runtime_seconds <= (MAX_IRRIGATION_SECONDS if scheduled else 3599)
            or (not scheduled and primary != native and not a_short_bound)
            or primary != claimed + timedelta(seconds=runtime_seconds)
            or not claimed <= started < primary <= stopped <= now):
        return {}
    packet = {
        "execution_id": execution.get("execution_id"),
        "zone_id": execution.get("zone_id"), "channel": execution.get("channel"),
        "eligibility_id": execution.get("eligibility_id"),
        "evidence_generation": execution.get("evidence_generation"),
        "observed_at": stopped.isoformat(), "actual_start": started.isoformat(),
        "actual_stop": stopped.isoformat(),
        "planned_runtime_minutes": execution.get("planned_runtime_minutes"),
        "verified_runtime_minutes": runtime_seconds / 60.0,
        "shutdown_verified": True, "objective_satisfied": True,
        "start_evidence_id": start.get("evidence_id"),
        "shutdown_evidence_id": shutdown.get("evidence_id"),
        "native_fail_stop_deadline": native.isoformat() if native is not None else None,
        **({"stop_mode": "scheduled"} if scheduled else {}),
        "physical_flow_confirmation": "Unavailable",
        "delivered_volume": "Unavailable", "flow_rate": "Unavailable",
        "actor": "ROOTLINE_CANONICAL_OUTCOME", "provenance": "canonical_post_segment",
    }
    packet["outcome_sha256"] = _digest(packet)
    return packet


def _valid_native_final_check(final, decision, output, now):
    scheduled = scheduled_execution(decision.get("execution_eligibility") or {})
    zones = {"A12345", "B12345", "C12345", "E12345"} if scheduled else {"B12345", "C12345"}
    if (type(final) is not NativeBCFinalCheck
            or decision.get("zone_id") not in zones
            or not isinstance(final.artifact, dict) or not isinstance(final.safety, dict)):
        return False
    snapshot, safety, artifact = final.snapshot, final.safety, final.artifact
    validate_native_bc_snapshot(snapshot, device_id=output["device_id"], channel=output["channel"],
        scheduled=scheduled)
    receipt = datetime.fromisoformat(str(snapshot.get("retrieved_at") or "").replace("Z", "+00:00"))
    if (receipt.tzinfo is None or receipt.utcoffset() is None
            or not timedelta(0) <= now - receipt <= timedelta(minutes=5)
            or safety.get("observed_at") != snapshot.get("retrieved_at")):
        return False
    # Eligibility accepts a trusted receipt when supplied. It must refer to
    # this same final observation, never a fresher timestamp pasted onto it.
    if snapshot.get("trusted_receipt_at") is not None:
        trusted = datetime.fromisoformat(str(snapshot["trusted_receipt_at"]).replace("Z", "+00:00"))
        if trusted != receipt:
            return False
    if scheduled_execution(artifact) != scheduled:
        return False
    if scheduled:
        # Scheduled execution owns OFF; its registry mapping is the safety
        # generation. Do not require the unrelated legacy inching baseline.
        generation = output.get("contract_sha256")
        generation_matches = (timed_control_enabled() and bool(generation)
            and safety.get("scheduled_generation") == generation
            and artifact.get("controller_safety_generation") == generation)
    else:
        generation = snapshot.get("commissioned_baseline_id")
        generation_matches = (bool(generation)
            and safety.get("controller_safety_generation") == generation
            and artifact.get("controller_safety_generation") == generation)
    outputs = {str(row["channel"]): row.get("output_state") for row in snapshot["channels"]}
    from modules.telemetry.rootline_command_acceptance import enabled, route_valid, MODE
    command_ready = (enabled() and artifact.get("acceptance_mode") == MODE
        and route_valid(snapshot, device_id=output["device_id"], channel=output["channel"], now=now))
    return (artifact.get("zone_id") == decision["zone_id"]
        and type(artifact.get("channel")) is int and artifact["channel"] == output["channel"]
        and safety.get("device_id") == output["device_id"]
        and type(safety.get("channel")) is int and safety["channel"] == output["channel"]
        and bool(snapshot.get("response_digest"))
        and safety.get("response_digest") == snapshot["response_digest"]
        and artifact.get("controller_response_digest") == snapshot["response_digest"]
        and generation_matches
        and (command_ready or (safety.get("relevant_outputs_off") is True
            and outputs == {str(channel): "OFF" for channel in range(1, 5)}))
        and artifact.get("provider_output_state") == outputs
        and _safe_configuration(safety, decision["zone_id"],
            stop_mode="scheduled" if scheduled else None, now=now))


def _safe_configuration(value, zone, *, stop_mode=None, now=None):
    try:
        output = commissioned_irrigation_contract(zone)
    except ValueError:
        return False
    if stop_mode == "scheduled":
        from modules.telemetry.rootline_command_acceptance import enabled, route_valid
        if enabled() and route_valid(value, device_id=output["device_id"], channel=output["channel"], now=now):
            return value.get("zone_id") == zone
        observed = _timestamp(value.get("observed_at")) if isinstance(value, dict) else None
        checked = _aware(now or datetime.now(timezone.utc))
        return (isinstance(value, dict) and value.get("scheduled_authoritative") is True
            and value.get("device_id") == output["device_id"] and value.get("channel") == output["channel"]
            and value.get("zone_id") == zone and value.get("output_state") == "OFF"
            and bool(value.get("response_digest")) and observed is not None
            and timedelta(0) <= checked-observed <= timedelta(minutes=5))
    return (isinstance(value, dict) and value.get("authoritative") is True
            and value.get("zone_id") == zone and value.get("channel") == output["channel"]
            and value.get("native_inching_enabled") is True
            and int(value.get("native_inching_seconds") or 0) == 3599
            and value.get("power_restoration_state") == "OFF"
            and value.get("schedules_enabled") is False
            and value.get("interlock_enabled") is False
            and value.get("scenes_enabled") is False)


def _output_binding(execution):
    if scheduled_execution(execution):
        output = get_device_contract(execution.get("zone_id"))
        if (not output or output.get("collection") != "irrigation_zones"
                or execution.get("device_id") != output["device_id"]
                or execution.get("channel") != output["channel"]):
            raise ValueError("rootline_execution_channel_binding_invalid")
        return output
    if execution.get("zone_id") == "A12345":
        # Durable stop/recovery duties survive revocation or an unavailable
        # commissioning read. This static binding is never used for new ON.
        output = get_device_contract("A12345")
        if (execution.get("device_id") != output["device_id"]
                or not str(execution.get("commissioning_id") or "").startswith("ROOTLINE-COMMISSION-")):
            raise ValueError("rootline_execution_channel_binding_invalid")
    else:
        output = commissioned_irrigation_contract(execution.get("zone_id"))
    if int(execution.get("channel") or 0) != output["channel"]:
        raise ValueError("rootline_execution_channel_binding_invalid")
    return output


def _release_configuration_containment(contained, decision, store, transport):
    """Release only a proven non-command caused by missing transport config."""
    evidence = contained.get("evidence") if isinstance(contained, dict) else None
    evidence = evidence if isinstance(evidence, dict) else {}
    if (evidence.get("transport_status") != "transport_not_configured"
            or evidence.get("shutdown_verified") is not True):
        return False
    try:
        output = commissioned_irrigation_contract(decision["zone_id"])
        readiness = transport.configuration_status(
            device_id=output["device_id"], channel=output["channel"])
        safety = transport.read_safety_configuration(
            device_id=output["device_id"], channel=output["channel"])
    except Exception:
        return False
    if (not isinstance(readiness, dict) or readiness.get("configured") is not True
            or not _safe_configuration(safety, decision["zone_id"],
                stop_mode=(decision.get("execution_eligibility") or {}).get("stop_mode"))
            or safety.get("relevant_outputs_off") is not True):
        return False
    released = store("release_zone_containment", {
        "execution_id": evidence.get("execution_id"),
        "zone_id": decision["zone_id"],
        "contained_execution_id": evidence.get("execution_id"),
        "reason": "transport_configuration_restored",
        "shutdown_verified": True,
        "controller_safety_generation": safety.get("controller_safety_generation"),
        "provider_evidence_id": safety.get("response_digest"),
    })
    return isinstance(released, dict) and released.get("success") is True


def _result(status, *, commands, messages, **extra):
    writes_farm_data = bool(extra.pop("writes_farm_data", False))
    return {"success": True, "status": status, "hardware_commands": commands,
            "telegram_messages": messages, "automatic_on_retry": False,
            "simultaneous_zones": False, "borehole_authority": False,
            "fertilizer_authority": False, "writes_farm_data": writes_farm_data,
            **extra}


def _notification_diagnostic_token(value, maximum=96):
    # Identifiers only: never stringify arbitrary errors or payloads.
    return value if (type(value) is str and 0 < len(value) <= maximum
        and all(c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for c in value)) else None


def _notify(notify, store, state, payload):
    identity = f"{payload.get('execution_id')}:{state}"
    claim = store("claim_notification", {**payload,
        "notification_identity": identity, "notification_state": state})
    if not isinstance(claim, dict) or claim.get("created") is not True:
        return {"confirmed": 0, "ambiguous": False,
                "status": "replayed_noop", "provider_message_id": ""}
    diagnostics = {}
    try:
        delivery = notify(state, {**payload, "notification_identity": identity})
    except Exception as exc:
        try:
            diagnostics["notification_error_type"] = _notification_diagnostic_token(type(exc).__name__)
        except Exception:
            pass
        cause = exc
        for _ in range(3):
            try:
                code = getattr(cause, "sqlstate", None)
            except Exception:
                code = None
            if (type(code) is str and len(code) == 5
                    and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" for c in code)):
                diagnostics["notification_sqlstate"] = code
                break
            try:
                cause = getattr(cause, "__cause__", None)
            except Exception:
                break
            if cause is None:
                break
        delivery = {"success": False, "status": "notification_delivery_failed"}
    delivery = delivery if isinstance(delivery, dict) else {}
    confirmed = bool(delivery.get("success") is True
                     and delivery.get("provider_delivery_confirmed") is True
                     and delivery.get("provider_message_id"))
    ambiguous = bool(delivery.get("provider_delivery_ambiguous") is True
                     or "ambiguous" in str(delivery.get("status") or ""))
    record = {**payload, **diagnostics,
              "notification_delivery_status": _notification_diagnostic_token(delivery.get("status")),
              "notification_identity": identity,
              "notification_state": state, "delivery_confirmed": confirmed,
              "delivery_ambiguous": ambiguous,
              "delivery_definitely_not_sent": (delivery.get("delivery_definitely_not_sent") is True
                  and not confirmed and not ambiguous and not delivery.get("provider_message_id")),
              "provider_message_id": str(delivery.get("provider_message_id") or "")}
    store("record_notification_delivery", record)
    return {"confirmed": int(confirmed), "ambiguous": ambiguous,
            "status": "confirmed" if confirmed else "ambiguous" if ambiguous else "failed",
            "provider_message_id": record["provider_message_id"]}


def _timestamp(value):
    try: return _aware(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError): return None


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                             default=str).encode()).hexdigest()
