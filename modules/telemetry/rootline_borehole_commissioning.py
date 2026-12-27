"""Fail-closed Borehole 1 commissioning and execution-plan contracts.

Command-inert: this module never calls a provider, grants authority, or infers
that an energised relay pumped water.
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import hashlib
import json
from modules.telemetry.rootline_device_registry import get_device_contract
from modules.telemetry.rootline_device_spine import load_device_record

VERSION = "rootline_borehole_commissioning_readiness.v2"
IDENTITY = "BOREHOLE-1-MINI-R4-CH1"
READBACK_MAX_AGE = timedelta(minutes=5)
COMMISSIONING_TEST_MAX_SECONDS = 4 * 60 * 60
BOREHOLE_FALLBACK_MAX_SECONDS = 10 * 60 * 60
DEVICE_KEY = "ewelink:ewelink_owner_account:1002851416:1"


def assess_borehole_commissioning_readiness(readback, *, canonical=None, physical=None, now=None):
    """Return an evidence-separated, non-actuating commissioning assessment."""
    now = _aware(now or datetime.now(timezone.utc))
    device = get_device_contract(IDENTITY)
    readback, canonical, physical = map(lambda value: dict(value or {}),
                                        (readback, canonical, physical))
    observed = _time(readback.get("retrieved_at") or readback.get("trusted_receipt_at"))
    channels = list(readback.get("channels") or ())
    target=channels[0] if len(channels)==1 and channels[0].get("channel")==1 else {}
    safety={**readback,**target}
    exact = (readback.get("device_id") == device["device_id"]
             and readback.get("device_name") == device["device_name"]
             and str(readback.get("model") or readback.get("device_model") or "").upper().replace(" ", "") == "MINIR4"
             and len(channels)==1 and target.get("output_state")=="OFF")
    current = observed is not None and not now < observed and now - observed <= READBACK_MAX_AGE
    fail_off = (safety.get("native_auto_off_enabled") is True
                and type(safety.get("native_auto_off_seconds")) is int
                and 1 <= safety["native_auto_off_seconds"] <= COMMISSIONING_TEST_MAX_SECONDS)
    conflicts = (readback.get("timers_enabled") is False
                 and readback.get("scenes_enabled") is False
                 and readback.get("interlock_enabled") is False
                 and safety.get("power_restoration_state") == "OFF")
    canonical_ok = _canonical_baseline_valid(canonical, device)
    blockers = []
    if not exact: blockers.append("exact_provider_device_channel_off_identity_unproven")
    if readback.get("online") is not True or not current: blockers.append("fresh_online_readback_unproven")
    if not fail_off: blockers.append("native_fail_off_not_configured_or_verified")
    if not conflicts: blockers.append("conflicting_paths_not_proven_disabled")
    if not canonical_ok: blockers.append("canonical_commissioned_baseline_absent")
    else: blockers.append("canonical_baseline_candidate_requires_registered_validator")
    fields = ("manual_isolation_location", "dry_run_protection_identity_and_test",
              "full_tank_cutoff_identity_and_test", "supply_pressure_or_flow_observation",
              "pump_current_or_motor_observation", "electrical_supply_identity",
              "maximum_routine_runtime_seconds")
    material = {"contract_version": VERSION, "identity": device["identity"],
        "provider": device["provider"], "provider_account_binding": device["provider_account_binding"],
        "device_id": device["device_id"], "device_name": device["device_name"],
        "model": device["model"], "channel": 1, "safe_state": "OFF",
        "maximum_test_seconds": safety["native_auto_off_seconds"] if fail_off else None,
        "governance_maximum_seconds": COMMISSIONING_TEST_MAX_SECONDS,
        "native_fail_off_required": True, "all_other_channels_off_required": True,
        "no_on_retry": True, "safe_repeated_off": True,
        "provider_off_verification_required": True, "physical_final_off_required": False,
        "provider_on_then_off_is_operational_proof": True,
        "commissioning_fields": {key: physical.get(key) or "Unknown" for key in fields},
        "required_provider_sequence": ["initial_off", "one_bounded_start", "authoritative_on",
            "native_or_primary_deadline", "state_setting_off", "authoritative_final_off"],
        "blockers": blockers, "commissioned": False,
        "authority_flag_enabled": False, "standing_authority": False}
    provider_ready = not any(item for item in blockers if item not in {
        "canonical_commissioned_baseline_absent"})
    return {**material, "readiness_sha256": _digest(material),
        "status": "Hold",
        "eligible_for_protected_commissioning": provider_ready and not canonical_ok,
        "eligible_for_routine_execution": False, "hardware_commands": 0,
        "provider_control_calls": 0, "writes_farm_data": False}


def prepare_borehole_execution_plan(*, need, commissioned_baseline, authority, provider,
                                    interlocks, energy, concurrency, requested_seconds,
                                    execution_id, now=None):
    """Prepare a digest-bound handoff for the existing coordinator; never execute."""
    now = _aware(now or datetime.now(timezone.utc))
    packets = {name: dict(value or {}) for name, value in {"need": need,
        "commissioned_baseline": commissioned_baseline, "authority": authority,
        "provider": provider, "interlocks": interlocks, "energy": energy,
        "concurrency": concurrency}.items()}
    maximum = packets["commissioned_baseline"].get("maximum_routine_runtime_seconds")
    continuous=packets["commissioned_baseline"].get("stop_mode")=="conditions"
    scheduled=packets["commissioned_baseline"].get("stop_mode")=="scheduled"
    native=maximum if scheduled else packets["commissioned_baseline"].get("native_fail_stop_seconds",maximum)
    seconds_ok = (type(requested_seconds) is int and requested_seconds > 0
                  and type(maximum) is int and type(native) is int
                  and requested_seconds <= min(maximum,native,BOREHOLE_FALLBACK_MAX_SECONDS))
    protection = borehole_protection_assessment(packets["commissioned_baseline"],
        packets["interlocks"], now=now)
    gates = {"canonical_need": packets["need"].get("eligible") is True,
        "commissioned_baseline": packets["commissioned_baseline"].get("current") is True,
        "standing_authority": packets["authority"].get("inside_standing_authority") is True,
        "provider_off": packets["provider"].get("authoritative") is True and packets["provider"].get("state") == "OFF",
        "dry_run": protection["dry_run"],
        "low_water": protection["low_water"],
        "supply_pressure": protection["supply_pressure"],
        "full_tank": protection["full_tank"],
        "energy": packets["energy"].get("eligible") is True,
        "concurrency": packets["concurrency"].get("borehole_claim_available") is True,
        "bounded_runtime": seconds_ok}
    if continuous:
        gates.pop("bounded_runtime")
        gates["condition_supervision"] = requested_seconds is None and maximum == 0
    blockers = [name for name, passed in gates.items() if not passed]
    identity = str(execution_id or "").strip()
    if not identity: blockers.append("execution_identity")
    # These are proposed identities only. The existing canonical store must mint
    # and claim the final identity before a future coordinator may use it.
    material = {"contract_version": VERSION, "proposed_execution_id": identity,
        "device_identity": IDENTITY, "requested_seconds": requested_seconds,
        "prepared_at": now.isoformat(), "evidence_sha256": _digest(packets), "gates": gates,
        "command_identities": {"on": identity + ":ON", "primary_off": identity + ":OFF:1",
            "recovery_off_2": identity + ":OFF:2", "recovery_off_3": identity + ":OFF:3"},
        "on_retry_allowed": False, "maximum_off_attempts": 3,
        "provider_receipts_required": ["on_acceptance", "on_readback", "each_off_acceptance", "final_off_readback"],
        "canonical_receipts_required": ["claim_before_on", "command_attempts", "outcome", "follow_up_trigger"],
        "physical_receipts_required": [],
        "operational_proof": "authoritative_provider_on_then_off",
        "recovery": {"on_ambiguous": "no_on_retry_then_bounded_off_and_contain",
            "restart": "load_active_claim_then_observe_or_bounded_off_never_new_on",
            "final_off_unproven": "repeat_safe_off_up_to_three_then_contain_and_manual_isolate",
            "follow_up": "reassess_on_canonical_evidence_change_or_stop_deadline"},
        "blockers": blockers + ["canonical_validator_and_coordinator_integration_absent"],
        "authority_consumed": False, "commands_issued": 0}
    return {**material, "plan_sha256": _digest(material),
        "status": "draft_hold_not_authorized_or_executed",
        "eligible_for_coordinator": False}


def borehole_protection_assessment(baseline, observations, *, now):
    """Separate installed protections from transient physical observations.

    A standing installed profile is accepted only from the loaded canonical
    commissioning envelope, positively bound to this device and evidence.
    Unknown protection types remain unknown. This does not report water level,
    pressure or current pumping, and an explicit unsafe/isolation observation
    always blocks the corresponding duty.
    """
    baseline, observations = dict(baseline or {}), dict(observations or {})
    if baseline.get("stop_mode") in {"scheduled", "conditions"} and baseline.get("current") is True:
        isolated=(observations.get("manual_isolation_active") is True
            or observations.get("manual_off_active") is True)
        return {"dry_run":not isolated and observations.get("dry_run_safe") is not False,
            "low_water":not isolated and observations.get("low_water_clear") is not False,
            "supply_pressure":not isolated and observations.get("supply_pressure_safe") is not False,
            "full_tank":not isolated and observations.get("full_tank_cutoff_fault") is not True}
    profile = baseline.get("installed_protection_profile") or {}
    verified = _time((profile.get("reference") or {}).get("observed_at"))
    bound = (baseline.get("current") is True and baseline.get("device_key") == DEVICE_KEY
        and profile.get("device_key") == DEVICE_KEY and profile.get("canonical_reference_resolved") is True
        and verified is not None and verified <= now
        and profile.get("manual_isolation_proven") is True)
    isolated = observations.get("manual_isolation_active") is True
    installed_dry_run = (bound and profile.get("pump_controller_internal_protection") is True
        and "dry_run" in (profile.get("covered_risks") or []))
    # Confirmed dry-run shutdown protects source-water absence. Pressure is not
    # an additional measurement prerequisite under the installed profile: this
    # is policy eligibility, never a fabricated pressure or current-water fact.
    installed = {"dry_run":installed_dry_run, "low_water":installed_dry_run,
        "supply_pressure":bound}
    fields = {"dry_run":"dry_run_safe", "low_water":"low_water_clear",
        "supply_pressure":"supply_pressure_safe"}
    gates = {gate: not isolated and observations.get(live) is not False
        and (observations.get(live) is True or installed[gate]) for gate, live in fields.items()}
    # Normal full storage is an expected controller cutoff, not a pump fault.
    gates["full_tank"] = (not isolated and observations.get("full_tank_cutoff_fault") is not True
        and (observations.get("full_tank_not_blocking") is True
            or (bound and profile.get("full_tank_cutoff_installed") is True)))
    return gates


def load_registered_borehole_baseline(*, connect_factory):
    """Load the canonical device spine and accept only a commissioned pump baseline.

    `load_device_record` already resolves every referenced commissioning-evidence
    row and standing-authority envelope.  This additional profile check prevents
    a valid record for a different output, provider, or physical effect from
    becoming Borehole 1 authority.
    """
    loaded = load_device_record(DEVICE_KEY, connect_factory=connect_factory)
    if not isinstance(loaded, dict):
        return None
    record = loaded.get("device_record") or {}
    from modules.telemetry.rootline_borehole_conditions import continuous_device_profile
    if (continuous_device_profile(record) and record.get("standing_authority") is True
            and record.get("commissioning_stage") == "standing_active"):
        # load_device_record has already resolved and validated the exact live
        # standing authority, including the approved continuous policy fields.
        return {"current": True, "stop_mode": "conditions", "device_identity": IDENTITY,
            "device_key": DEVICE_KEY, "provider": record["provider"],
            "provider_account_binding": record["provider_account_binding"],
            "device_id": record["device_id"], "channel": record["channel"], "safe_state": "OFF",
            "registry_generation": loaded["registry_generation"], "baseline_sha256": loaded["evidence_digest"],
            "maximum_routine_runtime_seconds": 0, "native_fail_stop_seconds": 0,
            "authority_envelope": dict(record.get("authority_envelope") or {})}
    from modules.telemetry.rootline_timed_control import timed_control_enabled,canonical_timed_authority
    scheduled=(timed_control_enabled() and record.get("stop_mode")=="scheduled"
        and canonical_timed_authority(loaded,connect_factory=connect_factory,identity=IDENTITY,
            requested_seconds=record.get("maximum_runtime_seconds")))
    if scheduled:
        return {"current":True,"stop_mode":"scheduled","device_identity":IDENTITY,
            "device_key":DEVICE_KEY,"provider":record["provider"],
            "provider_account_binding":record["provider_account_binding"],
            "device_id":record["device_id"],"channel":record["channel"],"safe_state":"OFF",
            "registry_generation":loaded["registry_generation"],"baseline_sha256":loaded["evidence_digest"],
            "maximum_routine_runtime_seconds":min(36000,record["maximum_runtime_seconds"]),
            "native_fail_stop_seconds":0,"authority_envelope":dict(record.get("authority_envelope") or {})}
    exact = (record.get("provider") == "ewelink"
        and record.get("provider_account_binding") == "ewelink_owner_account"
        and record.get("device_id") == "1002851416" and record.get("channel") == 1
        and record.get("device_type") == "pump" and record.get("safe_state") == "OFF"
        and record.get("physical_effect") == "Borehole 1 pump power"
        and record.get("commissioning_stage") == "standing_active"
        and record.get("standing_authority") is True
        and record.get("independent_physical_identity_proven") is True
        and record.get("independent_fail_stop_proven") is True
        and type(record.get("maximum_runtime_seconds")) is int
        and 0 < record["maximum_runtime_seconds"]
        and type(record.get("native_fail_stop_seconds")) is int
        and 0 < record["native_fail_stop_seconds"] <= record["maximum_runtime_seconds"])
    if not exact:
        return None
    profile = (record.get("authority_envelope") or {}).get("installed_protections") or {}
    reference = profile.get("reference") or {}
    installed = None
    if profile:
        from modules.telemetry.rootline_device_spine import (
            CanonicalAuthorityResolver, _valid_evidence, _resolved_evidence)
        material = {key:value for key,value in profile.items() if key != "reference"}
        if (_valid_evidence(reference) and reference.get("sha256") == _digest(material)
                and profile.get("device_key") == DEVICE_KEY
                and _resolved_evidence(reference,CanonicalAuthorityResolver(connect_factory).evidence(reference))):
            installed = {**profile,"canonical_reference_resolved":True}
    return {"current": True, "device_identity": IDENTITY, "device_key": DEVICE_KEY,
        "provider": record["provider"], "provider_account_binding": record["provider_account_binding"],
        "device_id": record["device_id"], "channel": record["channel"],
        "safe_state": record["safe_state"], "registry_generation": loaded["registry_generation"],
        "baseline_sha256": loaded["evidence_digest"],
        "maximum_routine_runtime_seconds": min(record["maximum_runtime_seconds"],record["native_fail_stop_seconds"],14400),
        "native_fail_stop_seconds": record["native_fail_stop_seconds"],
        # The historical commissioning identity stays intact. Only a fresh exact
        # MINI R4 proof may use the owner's later ten-hour fallback setting.
        "fallback_maximum_runtime_seconds": BOREHOLE_FALLBACK_MAX_SECONDS,
        "authority_envelope": dict(record.get("authority_envelope") or {}),
        "installed_protection_profile":installed}


def build_borehole_runtime_eligibility(*, need, baseline, authority, provider,
                                      interlocks, energy, requested_seconds, now=None, conditions=None):
    """Build one immutable canonical eligibility identity; never claim or command."""
    now = _aware(now or datetime.now(timezone.utc))
    continuous=baseline.get("stop_mode")=="conditions"
    scheduled=baseline.get("stop_mode")=="scheduled"
    configuration = None if scheduled or continuous else _borehole_provider_configuration(provider, now=now)
    if configuration and configuration["native_auto_off_seconds"] not in {
            baseline.get("native_fail_stop_seconds"), BOREHOLE_FALLBACK_MAX_SECONDS}:
        configuration = None
    effective = dict(baseline)
    if configuration:
        native = configuration["native_auto_off_seconds"]
        effective["native_fail_stop_seconds"] = native
        if native == BOREHOLE_FALLBACK_MAX_SECONDS:
            effective["maximum_routine_runtime_seconds"] = native
        else:
            effective["maximum_routine_runtime_seconds"] = min(
                int(baseline.get("maximum_routine_runtime_seconds") or 0), native)
    plan = prepare_borehole_execution_plan(need=need, commissioned_baseline=effective,
        authority=authority, provider=provider, interlocks=interlocks, energy=energy,
        concurrency={"borehole_claim_available": True},
        requested_seconds=requested_seconds, execution_id="PENDING", now=now)
    blockers = [item for item in plan["blockers"]
        if item != "canonical_validator_and_coordinator_integration_absent"]
    gates = dict(plan["gates"])
    if not scheduled and not continuous and isinstance(provider, dict) and "borehole_configuration" in provider and not configuration:
        gates["provider_off"] = False
        blockers.append("provider_configuration_unproven")
    if configuration:
        # An already-ON output is adopted without a command. It is never
        # relabelled OFF merely to pass the ordinary startup predicate.
        gates.pop("provider_off")
        gates["provider_state_safe"] = True
        blockers = [item for item in blockers if item != "provider_off"]
    if (scheduled or continuous) and not _scheduled_borehole_off(provider,now=now):
        gates["provider_off"]=False
        blockers.append("current_provider_off_unproven")
    if continuous:
        conditions = conditions if isinstance(conditions, dict) else {}
        gates["weather"] = conditions.get("start_eligible") is True
        gates["provider_off"] = _continuous_borehole_off(provider, now=now)
        blockers = [key for key, passed in gates.items() if not passed]
    from modules.telemetry.rootline_command_acceptance import enabled, route_valid, MODE
    command_mode = (enabled() and (continuous or scheduled)
        and route_valid(provider, device_id="1002851416", channel=1, now=now))
    if command_mode:
        gates.pop("provider_off", None)
        gates["command_route_ready"] = True
        blockers = [key for key, passed in gates.items() if not passed]
    material = {"contract_version": "rootline_borehole_runtime_eligibility.v5" if continuous else "rootline_borehole_runtime_eligibility.v4" if scheduled else "rootline_borehole_runtime_eligibility.v3" if configuration
            else "rootline_borehole_runtime_eligibility.v2",
        "device_key": DEVICE_KEY, "baseline_sha256": baseline.get("baseline_sha256"),
        "registry_generation": baseline.get("registry_generation"),
        "need_sha256": _digest(dict(need or {})), "evidence_sha256": plan["evidence_sha256"],
        "requested_seconds": requested_seconds, "native_fail_stop_seconds":effective.get("native_fail_stop_seconds"),
        "assessed_at": plan["prepared_at"],
        "gates": gates, "blockers": blockers}
    if configuration:
        material.update(provider_evidence=dict(provider),
            operation="adopt_observed_on" if provider["state"] == "ON" else "command_off_to_on",
            commissioned_native_fail_stop_seconds=baseline.get("native_fail_stop_seconds"))
    if scheduled or continuous:
        material.update(stop_mode="conditions" if continuous else "scheduled",device_id="1002851416",channel=1,
            auxiliary_device_id=IDENTITY,provider_evidence=dict(provider),operation="command_off_to_on")
    if continuous:
        material["condition_evidence"] = dict(conditions)
        material["energy_context"] = dict(energy or {})
    if command_mode:
        material.update(acceptance_mode=MODE, operation="command_on")
    reported_on = command_mode and (provider.get("command_route") or {}).get("reported_output_state") == "ON"
    if continuous and isinstance(provider, dict) and (provider.get("state") == "ON" or reported_on):
        # Taking responsibility for an observed run is not permission to start.
        # Keep failed start/protection evidence intact for immediate owned OFF.
        material.update(operation="adopt_observed_on", start_gates=dict(gates),
            adoption_interlocks=dict(interlocks or {}))
        gates = {key: gates[key] for key in (
            "commissioned_baseline", "standing_authority", "concurrency", "condition_supervision")}
        gates.update(provider_on=_continuous_borehole_on(provider, now=now),
            current_conditions=bool(conditions.get("event_id"))
                and type(conditions.get("stop_required")) is bool)
        blockers = [key for key, passed in gates.items() if not passed]
        if reported_on:
            gates.pop("provider_on", None)
            gates["command_route_ready"] = True
            material.update(operation="adopt_reported_on", acceptance_mode=MODE)
            blockers = [key for key, passed in gates.items() if not passed]
        material.update(gates=gates, blockers=blockers)
    digest = _digest(material)
    execution_id = "ROOTLINE-BOREHOLE-" + digest[:24].upper()
    return {**material, "eligibility_sha256": digest, "execution_id": execution_id,
        "consumption_key": "borehole:" + digest,
        "eligible": not blockers and all(gates.values()),
        "command_authority": False, "hardware_commands": 0}


def _borehole_provider_configuration(provider, *, now):
    """One exact current output/configuration proof, shared only before a claim."""
    if not isinstance(provider, dict):
        return None
    proof = provider.get("borehole_configuration")
    if not isinstance(proof, dict):
        return None
    observed = _time(provider.get("retrieved_at"))
    digest = provider.get("evidence_id")
    if (provider.get("authoritative") is not True or provider.get("state") not in {"ON", "OFF"}
            or provider.get("device_id") != "1002851416" or type(provider.get("channel")) is not int
            or provider["channel"] != 1 or observed is None or not timedelta(0) <= now-observed <= READBACK_MAX_AGE
            or not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or proof.get("device_id") != provider["device_id"] or proof.get("channel") != 1
            or proof.get("device_model") != "MINIR4" or proof.get("device_uiid") != 138
            or proof.get("response_digest") != digest or proof.get("retrieved_at") != provider.get("retrieved_at")
            or proof.get("output_state") != provider["state"] or proof.get("online") is not True
            or proof.get("observation_fresh") is not True or proof.get("provider_control_calls") != 0
            or proof.get("native_auto_off_enabled") is not True
            or type(proof.get("native_auto_off_seconds")) is not int
            or not 1 <= proof["native_auto_off_seconds"] <= BOREHOLE_FALLBACK_MAX_SECONDS
            or proof.get("power_restoration_state") != "OFF"
            or not (proof.get("timers_enabled") is False
                or proof.get("timers_only_turn_off") is True)
            or any(proof.get(key) is not False for key in
                ("scenes_enabled", "interlock_enabled"))):
        return None
    return proof


def advance_borehole_execution(*, eligibility, store, transport, now=None, stop_for_energy=False, clock=None,
                               defer_no_send_proof=None, stop_reason=None, stop_trigger=None):
    """Advance one exact Borehole execution with one ON and bounded OFF recovery."""
    from modules.telemetry.rootline_irrigation_execution_store import _valid_borehole_eligibility
    from modules.telemetry.rootline_ewelink_request_budget import (
        bind_execution_transport, prepare_execution_capacity)
    now = _aware(now or datetime.now(timezone.utc))
    clock = clock or (lambda: datetime.now(timezone.utc))
    from modules.telemetry.rootline_borehole_conditions import continuous_borehole
    active = store("load_active_borehole", None)
    if isinstance(active, dict):
        continuous = continuous_borehole(active)
        if continuous and active.get("stop_requested") is True:
            stop_for_energy = True
            stop_reason = active.get("stop_reason") or stop_reason
            stop_trigger = active.get("stop_trigger") or stop_trigger
        if continuous and stop_for_energy:
            active = {**active, **({"stop_reason": stop_reason} if stop_reason else {}),
                **({"stop_trigger": stop_trigger} if isinstance(stop_trigger, dict) else {})}
        transport = bind_execution_transport(transport, active)
        from modules.telemetry.rootline_command_acceptance import command_execution
        if command_execution(active):
            if active.get("state") == "Active" and not stop_for_energy and not active.get("stop_requested"):
                deadline = _time(active.get("primary_stop_deadline"))
                if continuous or deadline is not None and now < deadline:
                    if continuous:
                        from modules.telemetry.rootline_ewelink_request_budget import routine_execution_observation
                        from modules.telemetry.rootline_owned_deadlines import check_owned_deadline
                        check_owned_deadline()
                        try:
                            with routine_execution_observation({**active, "device_type": "borehole_pump_power"}):
                                reported = _read_borehole(transport, routine_read=True)
                        except Exception:
                            reported = {}
                        check_owned_deadline()
                        checked_at = _aware(clock())
                        if _later_reported_borehole_off(active, reported, now=checked_at):
                            # A report is not an OFF receipt. Retire the old
                            # command duty through its existing serialized OFF
                            # path; only a later normal eligibility cycle may ON.
                            return _finish_command_borehole({**active,
                                "stop_reason": "external_off_reported",
                                "stop_trigger": {"assessed_at": checked_at.isoformat(),
                                    "reported_off_evidence": reported,
                                    "physical_state": "Unverified"}},
                                store, transport, now=checked_at)
                    return _borehole_result("borehole_command_duty_active", execution=active, physical_state="Unverified")
            return _finish_command_borehole(active, store, transport, now=now)
        if active.get("on_not_dispatched") is True:
            from modules.telemetry.rootline_irrigation_coordinator import _retire_unsent_execution
            return _retire_unsent_execution(active, store, transport, defer_proof=defer_no_send_proof)
        claimed_at = _time(active.get("claimed_at"))
        if (active.get("state") in {"claimed","claimed_recovery_required"}
                and claimed_at is not None and timedelta(0)<=now-claimed_at<=timedelta(seconds=30)):
            return _borehole_result("borehole_claim_in_progress",execution=active)
        start = active.get("provider_start_evidence") or {}
        if start.get("authoritative") is not True or start.get("state") != "ON":
            deadline = _time(active.get("primary_stop_deadline"))
            if (not continuous and (deadline is None or now >= deadline)) or stop_for_energy:
                return _contain_failed_borehole_start(
                    {**active, "reason": "startup_deadline_or_safety_stop"}, store, transport)
            # An interrupted observation is not an OFF decision. The original
            # claim and native deadline remain consumed; only observe, never ON
            # again. A later exact ON can complete startup under that same claim.
            # Startup confirmation is an owned recovery read, not a routine
            # observation slot. Keep the existing execution-bound admission,
            # request limits and failure holds; pace only after proven ON.
            observed = _read_borehole(transport)
            now = _aware(clock())
            if not continuous and now >= deadline:
                return _contain_failed_borehole_start(
                    {**active, "reason": "startup_deadline_reached"}, store, transport)
            if observed.get("authoritative") is True and observed.get("state") == "ON":
                recovered = {**active, "state": "Active", "on_attempts": 1,
                    "provider_start_evidence": observed}
                marked = store("mark_borehole_active", recovered)
                if isinstance(marked, dict) and marked.get("success") is True:
                    return _borehole_result("borehole_start_observed", execution=recovered)
            elif observed.get("authoritative") is True and observed.get("state") == "OFF":
                return _contain_failed_borehole_start(
                    {**active, "reason": "startup_observed_off"}, store, transport)
            return _borehole_result("borehole_start_observation_pending", success=False,
                effects_unknown=True, execution=active,
                current_failure=observed.get("current_failure", {}))
        deadline = _time(active.get("primary_stop_deadline"))
        if active.get("state") == "Active" and (continuous or deadline is not None and now < deadline) and not stop_for_energy:
            from modules.telemetry.rootline_ewelink_request_budget import routine_execution_observation
            try:
                with routine_execution_observation({**active, "device_type": "borehole_pump_power"}):
                    observed = _read_borehole(transport)
            except Exception:
                observed = {"authoritative": False, "state": "Unknown"}
            now = _aware(clock())
            if observed.get("authoritative") is True and observed.get("state") == "OFF":
                return _finish_borehole(active, store, transport, now, clock=clock,
                    observed_off=observed)
            if not continuous and now >= deadline:
                return _finish_borehole(active, store, transport, now, clock=clock)
            return _borehole_result("borehole_active", execution=active,
                supervision_evidence_pending=observed.get("authoritative") is not True
                    or observed.get("state") != "ON")
        return _finish_borehole({**active, "energy_stop":stop_for_energy,
            **({"stop_reason":stop_reason} if stop_reason else {})}, store, transport, now, clock=clock)
    if not _valid_borehole_eligibility(eligibility):
        return _borehole_result("borehole_eligibility_invalid", success=False)
    continuous = continuous_borehole(eligibility)
    scheduled=eligibility.get("stop_mode")=="scheduled" or continuous
    native=eligibility.get("native_fail_stop_seconds",14400)
    from modules.telemetry.rootline_command_acceptance import command_execution, route_valid
    command_mode = command_execution(eligibility)
    adopting = continuous and eligibility.get("operation") in {"adopt_observed_on", "adopt_reported_on"}
    if scheduled:
        current=_read_borehole(transport, routine_read=True)
        expected = _continuous_borehole_on if adopting else _continuous_borehole_off
        route_ready = command_mode and route_valid(current, device_id="1002851416", channel=1, now=_aware(clock()))
        if command_mode and not adopting:
            state_ready = route_ready and _command_borehole_off(current, now=_aware(clock()))
        else:
            state_ready = route_ready or (expected(current, now=_aware(clock())) if continuous
                else _scheduled_borehole_off(current,now=_aware(clock())))
        if not state_ready:
            return _borehole_result("borehole_current_on_unproven" if adopting else "borehole_current_off_unproven",success=False,
                current_failure=current.get("current_failure", {}))
    if eligibility.get("contract_version") == "rootline_borehole_runtime_eligibility.v3":
        proof = _borehole_provider_configuration(eligibility.get("provider_evidence"), now=_aware(clock()))
        if not proof or proof["native_auto_off_seconds"] != native:
            return _borehole_result("borehole_native_readback_unproven", success=False)
    if eligibility.get("contract_version")=="rootline_borehole_runtime_eligibility.v2":
        try:
            safety=transport.read_safety_configuration(device_id="1002851416",channel=1)
        except Exception:
            return _borehole_result("borehole_native_readback_unproven",success=False)
        if (safety.get("authoritative") is not True
                or safety.get("native_inching_enabled") is not True
                or safety.get("native_inching_seconds")!=native):
            return _borehole_result("borehole_native_readback_changed",success=False)
    # Capacity admission is preparation, not a persisted hardware claim. Its
    # own finite permit deadline remains unchanged and is checked at the sender.
    execution = dict(eligibility)
    if scheduled and not adopting and not prepare_execution_capacity(transport, execution):
        return _borehole_result("provider_capacity_unavailable")
    # Start these clocks once, after preparation. Never retime an owned claim,
    # the original eligibility or the genuine final provider observation.
    now = _aware(clock())
    execution.update(state="claimed", claimed_at=now.isoformat(),
        primary_stop_deadline=None if continuous else (now + timedelta(seconds=eligibility["requested_seconds"])).isoformat(),
        native_fail_stop_deadline=None if scheduled else (now + timedelta(seconds=native)).isoformat(),
        on_attempts=0, off_attempts=0)
    if scheduled:
        # Keep canonical eligibility immutable; bind the genuine final output
        # observation already obtained above to this exact claim or adoption.
        execution["claim_provider_evidence"] = {**current,
            "execution_id": execution["execution_id"]}
    if eligibility.get("operation") in {"adopt_observed_on", "adopt_reported_on"}:
        # No ON edge, invented original start time, or claim of delivered water.
        # Legacy v3 retains its conservative native stop bound. Continuous v5
        # creates no deadline and takes only condition-based stop ownership.
        execution.update(state="Active", execution_origin="observed_external_on",
            original_start_at=None, provider_start_evidence=(current if adopting else eligibility["provider_evidence"]))
        if command_mode:
            execution.update(execution_origin="ha_reported_external_on", provider_start_evidence=None,
                command_adoption_evidence=current, physical_state="Unverified")
        adopted = store("adopt_borehole_observed_on", execution)
        if not isinstance(adopted, dict) or adopted.get("success") is not True:
            return _borehole_result("borehole_observed_on_adoption_unproven", success=False)
        if adopting:
            if adopted.get("created") is not True:
                # Another current owner or a retired replay is never this claim.
                return _borehole_result("borehole_observed_on_already_owned",
                    execution=adopted.get("execution"), writes_farm_data=False)
            execution = adopted.get("execution") or execution
            if execution.get("stop_requested") is True:
                # Durable takeover and its stop reason precede existing OFF slots.
                # A crash here is recovered by the ordinary active supervisor.
                return {**advance_borehole_execution(eligibility={}, store=store,
                    transport=transport, now=_aware(clock()), clock=clock),
                    "adopted_observed_on": True}
        return _borehole_result("borehole_observed_on_adopted" if adopted.get("created") is True
            else "borehole_observed_on_already_owned", execution=execution,
            writes_farm_data=adopted.get("created") is True)
    if not scheduled and not prepare_execution_capacity(transport, execution):
        return _borehole_result("provider_capacity_unavailable")
    transport = bind_execution_transport(transport, execution)
    claim = store("claim_borehole_before_on", execution)
    if not isinstance(claim, dict) or claim.get("created") is not True:
        reason = claim.get("status") if isinstance(claim, dict) else None
        if reason not in {"borehole_claim_incomplete", "canonical_borehole_eligibility_unproven",
                "borehole_current_observation_unproven", "material_load_active", "execution_replay"}:
            reason = "borehole_claim_conflict"
        return _borehole_result(reason,
            success=isinstance(claim, dict) and claim.get("success") is True)
    on = store("dispatch_borehole_on_edge", {**execution, "dispatch":lambda:
        transport.set_state(device_id="1002851416", channel=1, state="ON",
            idempotency_key=execution["execution_id"] + ":ON")})
    store("record_borehole_on_outcome", {**execution, "on_attempts": 1, "on_outcome": on})
    if command_mode:
        from modules.telemetry.rootline_command_acceptance import accepted
        if on.get("provider_command_attempted") is False and on.get("status") == "controller_not_sent":
            from modules.telemetry.rootline_irrigation_coordinator import _retire_unsent_execution
            return _retire_unsent_execution(execution, store, transport)
        if accepted(on, execution, "ON"):
            active = {**execution, "state": "Active", "on_attempts": 1,
                "command_on_receipt": on, "physical_state": "Unverified"}
            marked = store("mark_borehole_active", active)
            if isinstance(marked, dict) and marked.get("success") is True:
                return _borehole_result("borehole_on_command_accepted", commands=1, execution=active)
        return _finish_command_borehole(execution, store, transport, now=_aware(clock()))
    if execution.get("provider_capacity_permit") and on.get("provider_command_attempted") is False:
        from modules.telemetry.rootline_irrigation_coordinator import _retire_unsent_execution
        return _retire_unsent_execution(execution, store, transport)
    started = _read_borehole(transport)
    if started.get("authoritative") is not True or started.get("state") != "ON":
        if (started.get("authoritative") is True and started.get("state") == "OFF"
                or (not continuous and _aware(clock()) >= _time(execution["primary_stop_deadline"]))):
            return _contain_failed_borehole_start(
                {**execution, "reason": "startup_observed_off_or_deadline"}, store, transport)
        return _borehole_result("borehole_start_observation_pending", commands=1,
            success=False, effects_unknown=True, execution=execution,
            current_failure=started.get("current_failure", {}))
    active = {**execution, "state": "Active", "on_attempts": 1,
        "provider_start_evidence": started}
    marked=store("mark_borehole_active", active)
    if not isinstance(marked,dict) or marked.get("success") is not True:
        return _contain_failed_borehole_start(
            {**active,"reason":"active_persistence_unproven"},store,transport)
    return _borehole_result("borehole_started", commands=1, execution=active)


def _later_reported_borehole_off(active, reported, *, now):
    """A later HA report can contradict a command, never prove physical OFF."""
    from modules.telemetry.rootline_command_acceptance import active_command, route_valid
    if not active_command(active, now=now) or not route_valid(
            reported, device_id="1002851416", channel=1, now=now):
        return False
    route = reported.get("command_route", reported)
    changed = _time(route.get("reported_state_changed_at"))
    updated = _time(route.get("reported_state_updated_at"))
    checked = _time(route.get("route_checked_at"))
    start = _time((active.get("command_on_receipt") or {}).get("accepted_at")
        or active.get("claimed_at"))
    return (route.get("reported_output_state") == "OFF"
        and route.get("reported_state_source") == "home_assistant_entity_report_not_independently_verified"
        and start is not None and changed is not None and updated is not None
        and checked is not None and start < changed <= updated <= checked <= now)


def _finish_command_borehole(active, store, transport, *, now):
    from modules.telemetry.rootline_command_acceptance import command_confirmed as accepted, terminal
    prior = store("load_borehole_off_attempts", active["execution_id"]) or []
    off = next((row.get("outcome") for row in prior if accepted(row.get("outcome"), active, "OFF")), None)
    def abort_startup():
        # The existing store validates the actual immutable claim and OFF fence,
        # then reads again under both locks. Earlier cached OFF cannot suffice.
        result = store("record_borehole_aborted", {**active,
            "reason": "restart_without_verified_start", "read_final_off": lambda: _read_borehole(transport)})
        if isinstance(result, dict) and result.get("success") is True:
            return _borehole_result("borehole_start_aborted", commands=0, success=False,
                execution=result.get("execution"), writes_farm_data=result.get("created") is True,
                objective_satisfied=False)
        return None
    failed_start = active.get("action") == "claim_borehole_before_on"
    if off is None and failed_start:
        aborted = abort_startup()
        if aborted is not None:
            return aborted
    commands = 0 if off else _stop_borehole(active, store, transport)
    if off is None:
        rows = store("load_borehole_off_attempts", active["execution_id"]) or []
        off = next((row.get("outcome") for row in rows if accepted(row.get("outcome"), active, "OFF")), None)
    if off is None and failed_start and commands:
        aborted = abort_startup()
        if aborted is not None:
            return {**aborted, "hardware_commands": commands}
    if off is None:
        store("contain_borehole", {**active, "shutdown_verified": False, "command_duty_closed": False})
        return _borehole_result("borehole_off_command_unknown", commands=commands, success=False,
            execution=active, effects_unknown=True)
    completed = terminal(active, off, now=max(now, _time(off["accepted_at"])))
    result = store("record_borehole_completed", completed)
    if not isinstance(result, dict) or result.get("success") is not True:
        return _borehole_result("borehole_command_completion_persistence_unproven", commands=commands, success=False, execution=active)
    return _borehole_result("borehole_off_command_accepted", commands=commands, execution=completed,
        command_duty_closed=True, physical_state="Unverified")


def _finish_borehole(active, store, transport, now, *, clock=None, observed_off=None):
    commands = 0 if observed_off is not None else _stop_borehole(active, store, transport)
    final = observed_off if observed_off is not None else _read_borehole(transport)
    if final.get("authoritative") is not True or final.get("state") != "OFF":
        store("contain_borehole", {**active, "shutdown_verified": False,
            "provider_final_off_evidence": final})
        return _borehole_result("borehole_shutdown_unverified", commands=commands,
            success=False, execution=active)
    now=_aware((clock or (lambda: datetime.now(timezone.utc)))())
    canonical = {"execution_id": active["execution_id"], "final_state": "OFF",
        "evidence_id": "CANONICAL-" + _digest({"execution": active["execution_id"],
            "final": final})[:24].upper()}
    provider = {**final, "execution_id": active["execution_id"],
        "evidence_id": str(final.get("evidence_id") or final.get("response_digest") or "")}
    from modules.telemetry.rootline_borehole_conditions import continuous_borehole
    if continuous_borehole(active) and observed_off is not None and not active.get("stop_reason"):
        active = {**active, "stop_reason": "provider_observed_off_cause_unknown"}
    completed = {**active, "action": "record_borehole_completed", "state": "Completed",
        "completed_at": now.isoformat(), "shutdown_verified": True,
        "operational_proof": "provider_app_on_to_off",
        "canonical_completion_evidence": canonical,
        "provider_final_off_evidence": provider}
    recorded = store("record_borehole_completed", completed)
    if not isinstance(recorded, dict) or recorded.get("success") is not True:
        return _borehole_result("borehole_completion_persistence_unproven",
            commands=commands, success=False, execution=completed)
    return _borehole_result("borehole_completed", commands=commands, execution=completed)


def _stop_borehole(execution, store, transport):
    """The store consumes each OFF slot before its lock-serialized provider send."""
    from modules.telemetry.rootline_command_acceptance import command_execution
    if command_execution(execution):
        from modules.telemetry.rootline_controller_shutdown import bounded_off
        return bounded_off(execution, store, transport)["commands"]
    commands = 0
    from modules.telemetry.rootline_borehole_conditions import continuous_borehole
    trigger = ({key: execution.get(key) for key in ("stop_reason", "stop_trigger")}
        if continuous_borehole(execution) else {})
    prior = store("load_borehole_off_attempts", execution["execution_id"]) or []
    used = {int(row.get("attempt") or 0) for row in prior if isinstance(row, dict)}
    for attempt in range(1, 4):
        if attempt in used:
            continue
        outcome = store("dispatch_borehole_off_edge", {"execution_id": execution["execution_id"],
            **trigger, "attempt": attempt, "dispatch": lambda attempt=attempt:
                transport.set_state(device_id="1002851416", channel=1, state="OFF",
                    idempotency_key=f"{execution['execution_id']}:OFF:{attempt}")})
        if not isinstance(outcome, dict):
            break
        commands += int(outcome.get("provider_command_attempted") is True)
        if outcome.get("accepted_unambiguous") is True:
            break
    return commands


def _contain_failed_borehole_start(execution, store, transport):
    """A failed ON edge may drive OFF but can never create completion truth."""
    commands = _stop_borehole(execution, store, transport)
    aborted = store("record_borehole_aborted", {**execution,
        "read_final_off": lambda: _read_borehole(transport)})
    if (isinstance(aborted, dict) and aborted.get("success") is True
            and isinstance(aborted.get("execution"), dict)):
        return _borehole_result("borehole_start_aborted", commands=commands,
            success=False, writes_farm_data=aborted.get("created") is True,
            execution=aborted["execution"])
    final = ((aborted or {}).get("provider_final_off_evidence") or {}) if isinstance(aborted, dict) else {}
    verified = final.get("authoritative") is True and final.get("state") == "OFF"
    contained = {**execution, "shutdown_verified": verified,
        "provider_final_off_evidence": final}
    store("contain_borehole", contained)
    return _borehole_result("borehole_start_failure_contained" if verified
        else "borehole_shutdown_unverified", commands=commands, success=False,
        execution=contained)


def _read_borehole(transport, *, routine_read=False):
    try:
        return transport.read_output_state(device_id="1002851416", channel=1,
            **({"routine_read": True} if routine_read else {}))
    except Exception as exc:
        from modules.telemetry.rootline_failure_diagnostics import exception_failure
        return {"authoritative": False, "state": "Unknown",
            "current_failure": exception_failure(exc)}


def _borehole_result(status, *, commands=0, success=True, **extra):
    from modules.telemetry.rootline_borehole_conditions import continuous_borehole
    execution = extra.get("execution") or {}
    if continuous_borehole(execution):
        extra.update(operation_mode="continuous", planned_stop_at=None,
            stop_supervision="owned_condition_checks", water_delivery="Unmeasured",
            stop_reason=execution.get("stop_reason"), energy_context=execution.get("energy_context"))
    return {"success": success, "status": status, "hardware_commands": commands,
        "automatic_on_retry": False, "maximum_off_attempts": 3,
        "physical_presence_required": False, "preview_confirmation_required": False,
        **extra}


def _canonical_baseline_valid(value, device):
    return (value.get("current") is True and value.get("device_identity") == IDENTITY
        and value.get("device_id") == device["device_id"] and value.get("channel") == 1
        and type(value.get("commissioning_generation")) is int
        and value.get("commissioning_generation") > 0
        and len(str(value.get("baseline_sha256") or "")) == 64)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _aware(value):
    if not isinstance(value, datetime) or value.tzinfo is None: raise ValueError("aware_time_required")
    return value.astimezone(timezone.utc)


def _time(value):
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (TypeError, ValueError): return None


def _command_borehole_off(value, *, now):
    """Use the exact normalized provider OFF, never route/HA echo as state."""
    from modules.telemetry.rootline_ifttt_transport import output_evidence_from_snapshot
    from modules.telemetry.rootline_command_acceptance import route_valid
    if not isinstance(value, dict) or not route_valid(value, device_id="1002851416", channel=1, now=now):
        return False
    normalized = output_evidence_from_snapshot(value.get("command_route", value), device_id="1002851416", channel=1)
    observed = _time(value.get("retrieved_at"))
    return (normalized.get("authoritative") is True and normalized.get("state") == "OFF"
        and value.get("authoritative") is True and value.get("state") == "OFF"
        and value.get("device_id") == "1002851416" and type(value.get("channel")) is int and value["channel"] == 1
        and all(value.get(key) == normalized.get(key) for key in ("evidence_id", "retrieved_at"))
        and observed is not None and timedelta(0) <= now-observed <= timedelta(seconds=30))


def _scheduled_borehole_state(value, *, now, state):
    value=value if isinstance(value,dict) else {}
    observed=_time(value.get("retrieved_at") or value.get("observed_at"))
    configuration=value.get("borehole_configuration") or {}
    digest=value.get("evidence_id")
    return (value.get("authoritative") is True and value.get("state")==state
        and value.get("device_id")=="1002851416" and type(value.get("channel")) is int
        and value["channel"]==1 and observed is not None
        and timedelta(0)<=now-observed<=timedelta(seconds=30)
        and isinstance(digest,str) and len(digest)==64
        and configuration.get("online") is True)


def _scheduled_borehole_off(value, *, now):
    return _scheduled_borehole_state(value, now=now, state="OFF")


def _continuous_borehole_on(value, *, now):
    return (_scheduled_borehole_state(value, now=now, state="ON")
        and (value.get("borehole_configuration") or {}).get("native_auto_off_enabled") is False)


def _continuous_adoption_stop(execution, *, conditions, interlocks, now):
    """Preserve current adverse evidence; missing readings alone do not stop."""
    energy = execution.get("energy_context") or {}
    protection = (interlocks.get("manual_off_active") is True
        or interlocks.get("manual_isolation_active") is True
        or any(interlocks.get(key) is False for key in ("dry_run_safe", "low_water_clear", "supply_pressure_safe"))
        or interlocks.get("full_tank_cutoff_fault") is True
        or conditions.get("protection_safe") is False)
    energy_stop = energy.get("fresh") is True and energy.get("eligible") is False
    reason = ("explicit_protection_or_manual_stop" if protection
        else conditions.get("reason") or "observed_rain_stop" if conditions.get("stop_required") is True
        else energy.get("reason") or "energy_stop" if energy_stop else None)
    if not reason:
        return {}
    return {"stop_requested": True, "stop_reason": reason, "stop_trigger": {
        "assessed_at": now.isoformat(), "condition_event_id": conditions.get("event_id"),
        "condition_reason": conditions.get("reason"), "condition_assessed_at": conditions.get("assessed_at"),
        "energy_stop": energy_stop, "energy_reason": energy.get("reason") if energy_stop else None,
        "energy_context": energy, "protection_reader_safe": not protection,
        "condition_stop_required": conditions.get("stop_required"),
        "adoption_interlocks": dict(interlocks)}}


def _continuous_borehole_off(value, *, now):
    """The real native timer must be disabled before admitting the new mode."""
    return (_scheduled_borehole_off(value, now=now)
        and (value.get("borehole_configuration") or {}).get("native_auto_off_enabled") is False)
