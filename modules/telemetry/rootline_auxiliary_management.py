"""Pure planning contracts for ROOTLINE irrigation auxiliary work.

Fertilizer support is deliberately separate from irrigation-zone ranking and
delivery debt.  These functions persist nothing, schedule nothing and command
nothing; they produce typed work/eligibility packets for the existing
coordinator boundary.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from modules.telemetry.rootline_device_registry import get_device_contract
from modules.telemetry.rootline_timed_control import timed_control_enabled

SAST = ZoneInfo("Africa/Johannesburg")
BATCH_CONTRACT = "rootline_fertilizer_batch.v1"
TASK_CONTRACT = "rootline_irrigation_auxiliary_task.v1"
ELIGIBILITY_CONTRACT = "rootline_auxiliary_eligibility.v1"
MAX_MIX_SECONDS = 1800
MAX_DAILY_MIX_MINUTES = 30
MIX_SESSION_SECONDS = 600
INJECTION_SECONDS = 120
MIN_PREFLOW_SECONDS = 600
MIN_PULSE_SPACING_SECONDS = 600
MIN_FLUSH_SECONDS = 600


def build_fertilizer_batch_lifecycle(*, observations=None, executions=None, now=None,
                                     previous_work_item_key=None):
    now = _aware(now or datetime.now(timezone.utc)).astimezone(SAST)
    observations = [deepcopy(row) for row in observations or [] if isinstance(row, dict)]
    executions = [deepcopy(row) for row in executions or [] if isinstance(row, dict)]
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0,
        second=0, microsecond=0)
    next_due = monday + timedelta(days=7)
    prepared = [row for row in observations
        if row.get("event_type") == "fertilizer_batch_prepared"
        and _time(row.get("observed_at")) is not None
        and monday <= _time(row.get("observed_at")).astimezone(SAST) <= now < next_due]
    latest = max(prepared, key=lambda row:_time(row.get("observed_at"))) if prepared else None
    batch_at = _time(latest.get("observed_at")) if latest else None
    period_start=batch_at or monday.astimezone(timezone.utc)
    refill = [row for row in observations if row.get("event_type") == "water_only_refill"
              and _time(row.get("observed_at")) is not None
              and period_start <= _time(row.get("observed_at")) <= now.astimezone(timezone.utc)]
    adverse = [row for row in observations if row.get("event_type") in {
        "fertilizer_batch_empty", "fertilizer_batch_unsafe", "fertilizer_batch_not_ready"}
        and _time(row.get("observed_at")) is not None
        and period_start <= _time(row["observed_at"]) <= now.astimezone(timezone.utc)]
    state = ("batch_unavailable" if adverse else
        "batch_reported_prepared" if latest else "monday_batch_due")
    scoped_executions=[row for row in executions
        if row.get("shutdown_verified") is True
        and _time(row.get("completed_at")) is not None
        and period_start <= _time(row.get("completed_at")) <= now.astimezone(timezone.utc)
        and (not latest or not row.get("batch_generation")
             or row.get("batch_generation")==latest.get("batch_generation"))]
    material = {"contract_version":BATCH_CONTRACT,"week_start":monday.date().isoformat(),
        "state":state,"batch_timestamp":batch_at.isoformat() if batch_at else None,
        "recipe":latest.get("recipe","Unknown") if latest else "Unknown",
        "concentration":latest.get("concentration","Unknown") if latest else "Unknown",
        "nutrient_dose":"Unknown","water_only_refill_count":len(refill),
        "dilution_acknowledged":bool(refill),"next_batch_due":next_due.isoformat(),
        "mixing_execution_ids":sorted(str(row.get("execution_id")) for row in scoped_executions
            if row.get("device_type")=="fertilizer_mixer"),
        "injection_execution_ids":sorted(str(row.get("execution_id")) for row in scoped_executions
            if row.get("device_type")=="fertilizer_injection_valve"),
        "invalid_timestamp_evidence_count":sum(1 for row in observations
            if row.get("event_type") in {"fertilizer_batch_prepared","water_only_refill"}
            and _time(row.get("observed_at")) is None)}
    digest=_digest(material)
    reminder={"work_item_type":"fertilizer_batch_due","collection":"irrigation_auxiliary_tasks",
        "deduplication_key":f"ROOTLINE-FERTILIZER-BATCH-{monday.date().isoformat()}",
        "emit":state=="monday_batch_due" and previous_work_item_key !=
            f"ROOTLINE-FERTILIZER-BATCH-{monday.date().isoformat()}",
        "owner_text":"Please prepare this week's fertilizer batch."}
    # Executions do not create a new physical batch identity. Refills invalidate
    # a previous premix through mixed_after, without inventing a fresh batch.
    identity = _digest({"week_start": material["week_start"],
        "batch_timestamp": material["batch_timestamp"]})
    mixed_after = max([period_start] + [_time(row["observed_at"]) for row in refill])
    return {**material,"batch_generation":"ROOTLINE-BATCH-"+identity[:24].upper(),
        "mixed_after": mixed_after.isoformat(),
        "preparation_intake_hint": "Tell Oom Sakkie: Fertilizer batch prepared today.",
        "batch_sha256":digest,"monday_work_item":reminder,"command_authority":False,
        "hardware_control":False}


def mixer_configuration_preview():
    contract=get_device_contract("FERTILIZER-MIXER-CH2")
    return {"status":"preview_only","apply_configuration":False,
        "device_id":contract["device_id"],"channel":2,"physical_name":"Kunsmis Meng",
        "before":{"native_inching_enabled":"readback_required",
                  "native_inching_seconds":"readback_required"},
        "after":{"native_inching_enabled":True,"native_inching_seconds":1800,
                 "power_restoration_state":"OFF"},
        "required_preconditions":["authoritative_provider_readback",
            "no_conflicting_schedule_timer_scene_or_interlock",
            "owner_present_for_supervised_physical_commissioning"],
        "command_authority":False,"configuration_authority":False}


def build_fertilized_irrigation_sequence(*, zone_id, irrigation_runtime_seconds=3599):
    if zone_id not in {"B12345","C12345"} or not 1800 <= int(irrigation_runtime_seconds) <= (7200 if timed_control_enabled() else 3599):
        raise ValueError("fertilized_irrigation_envelope_invalid")
    stages=[
        {"stage":"pre_mix","device_type":"fertilizer_mixer","maximum_seconds":1800,
         "optional_when":"owner_independent_mixing_programme"},
        {"stage":"verify_current_batch_premix","required":False},
        {"stage":"start_irrigation","zone_id":zone_id,"via":"existing_bc_coordinator"},
        {"stage":"clean_water_preflow","minimum_seconds":600},
        {"stage":"injection_pulse_1","device_type":"fertilizer_injection_valve",
         "maximum_seconds":120,"fresh_eligibility":True},
        {"stage":"verify_injection_off_1","required":True},
        {"stage":"pulse_spacing","minimum_seconds":600},
        {"stage":"injection_pulse_2","device_type":"fertilizer_injection_valve",
         "maximum_seconds":120,"fresh_eligibility":True},
        {"stage":"verify_injection_off_2","required":True},
        {"stage":"clean_water_flush","minimum_seconds":600},
        {"stage":"verified_irrigation_shutdown","via":"existing_bc_coordinator"},
    ]
    pulse_limit=4 if timed_control_enabled() and int(irrigation_runtime_seconds)>3600 else 2
    if pulse_limit==4:
        stages[-1:-1]=[
            {"stage":"second_hour_preflow","minimum_seconds":600,"phase_number":2},
            {"stage":"injection_pulse_3","maximum_seconds":120,"fresh_eligibility":True},
            {"stage":"verify_injection_off_3","required":True},
            {"stage":"pulse_spacing","minimum_seconds":600},
            {"stage":"injection_pulse_4","maximum_seconds":120,"fresh_eligibility":True},
            {"stage":"verify_injection_off_4","required":True},
            {"stage":"clean_water_flush","minimum_seconds":600}]
    return {"contract_version":"rootline_fertilized_irrigation_sequence.v1",
        "collection":"irrigation_auxiliary_tasks","zone_id":zone_id,
        "irrigation_runtime_seconds":int(irrigation_runtime_seconds),"stages":stages,
        "mixing_and_injection_simultaneous":False,"max_injection_pulses":pulse_limit,
        "irrigation_may_complete_if_fertilizer_fails":True,
        "fertilizer_debt_recorded_separately":True,"nutrient_dose":"Unknown",
        "concentration":"Unknown","delivered_volume":"Unavailable",
        "command_authority":False,"hardware_control":False}


def build_auxiliary_tasks(*, batch, power=None, verified_mixing=None,
                          mixing_history_complete_through=None,
                          active_irrigation_context=None, now=None, owner_controls=None):
    now=_aware(now or datetime.now(timezone.utc)); power=power if isinstance(power,dict) else {}
    today=now.astimezone(SAST).date().isoformat()
    accounting = mixing_daily_accounting(verified_mixing, now=now, batch=batch)
    from modules.telemetry.rootline_command_acceptance import enabled as command_mode_enabled
    command_sessions = command_mode_enabled() and timed_control_enabled()
    session = accounting.get("mixer_session") if command_sessions else None
    used = accounting["reserved_seconds"] / 60
    remaining=max(0,MAX_DAILY_MIX_MINUTES-used)
    available_seconds = (session["maximum_duration_seconds"] if session else 0) if command_sessions else min(MIX_SESSION_SECONDS,int(remaining*60))
    from modules.telemetry.rootline_owner_auxiliary_policy import mixer_owner_capacity_seconds, injection_policy_context
    available_seconds = min(available_seconds, mixer_owner_capacity_seconds(accounting, owner_controls, now=now))
    if command_sessions:
        midnight = now.astimezone(SAST).replace(hour=0, minute=0, second=0, microsecond=0)+timedelta(days=1)
        available_seconds = min(available_seconds, max(0, int((midnight-now).total_seconds())))
        from modules.telemetry.rootline_cycle_budget import ON_START_WINDOW_SECONDS
        if available_seconds <= ON_START_WINDOW_SECONDS:
            available_seconds = 0
    complete_at=_time(mixing_history_complete_through)
    history_complete=(accounting["history_valid"] and (not command_sessions or accounting["session_history_valid"]) and complete_at is not None
        and timedelta(0)<=now-complete_at<=timedelta(minutes=5))
    from modules.telemetry.rootline_energy_policy import managed_energy_decision
    energy = managed_energy_decision(power, now=now, owner_controls=owner_controls)
    has_power = energy["fresh"]
    low_power = not energy["mixing_eligible"]
    batch_ready=(batch.get("state")=="batch_reported_prepared" or
        (timed_control_enabled() and batch.get("state")=="monday_batch_due"))
    mixer_ready=batch_ready or timed_control_enabled()
    command_target_met = (command_sessions and history_complete
        and accounting["command_accounted_microseconds"] >= 1_800_000_000
        and accounting["command_shortfall_microseconds"] == 0)
    mixer_status=("Await batch" if not mixer_ready
                  else "Needs Data" if not history_complete else (
                      "Completed" if command_target_met or accounting["controller_completed_seconds"] >= 1800
                      else "Budget reserved") if available_seconds==0
                  else "Needs Data" if not has_power
                  else "Run later" if low_power else "Run now")
    mixer={"contract_version":TASK_CONTRACT,"auxiliary_task_id":
        f"ROOTLINE-MIX-{today}","collection":"irrigation_auxiliary_tasks",
        "auxiliary_device_id":"FERTILIZER-MIXER-CH2","device_type":"fertilizer_mixer",
        "decision":mixer_status,"planned_seconds":available_seconds
            if history_complete else 0,
        "reserved_minutes_today":used if history_complete else "Unknown",
        "controller_completed_minutes_today":accounting["controller_completed_seconds"]/60,
        "remaining_verified_minutes_today":remaining if history_complete else "Unknown",
        **({"known_reserved_remainder_seconds":accounting["known_residual_microseconds"]/1_000_000,
            "command_accounted_seconds_today":accounting["command_accounted_microseconds"]/1_000_000,
            "command_shortfall_seconds_today":accounting["command_shortfall_microseconds"]/1_000_000,
            "physical_mixing_outcome":"Unknown"} if command_sessions else {}),
        "reason":("fertilizer_batch_not_reported_prepared" if not mixer_ready
                  else "mixing_history_incomplete" if not history_complete
                  else "daily_command_mixing_target_met" if command_target_met
                  else "daily_mixing_budget_reserved" if available_seconds==0
                  else "power_evidence_unavailable" if not has_power
                  else "prefer_solar_or_soc_window" if low_power
                  else "batch_support_mixing"),
        "does_not_block_bc_irrigation":True,"command_authority":False}
    injection_context=(active_irrigation_context
        if isinstance(active_irrigation_context,dict) else {})
    injection_context = injection_policy_context(injection_context, owner_controls, now=now)
    injection_ready=(batch_ready and injection_context.get("fertilizer_needed") is True
        and _injection_gate(injection_context,now) is None)
    from modules.telemetry.rootline_owner_auxiliary_policy import owner_injection_policy
    configured_program = owner_injection_policy(owner_controls, now=now)
    injection={"configured_program": configured_program,
        "active_program": None,  # This advisory does not read a pinned active child claim.
        "active_program_status": "unavailable_from_advisory",
        "contract_version":TASK_CONTRACT,"auxiliary_task_id":
        f"ROOTLINE-INJECTION-{today}","collection":"irrigation_auxiliary_tasks",
        "auxiliary_device_id":"FERTILIZER-INJECTION-CH1",
        "device_type":"fertilizer_injection_valve",
        "decision":"Run now" if injection_ready else "Await eligible irrigation",
        **({"reason": "Injection count changes take effect on the next camp run"}
            if not _pulse_policy_compatible(injection_context) else {}),
        "pulse_seconds":_injection_seconds(injection_context),"maximum_pulses_per_segment":_pulse_limit(injection_context),"nutrient_dose":"Unknown",
        "concentration":batch.get("concentration","Unknown"),
        "does_not_block_bc_irrigation":True,"command_authority":False}
    return {"irrigation_auxiliary_devices":["FERTILIZER-INJECTION-CH1",
        "FERTILIZER-MIXER-CH2"],"irrigation_auxiliary_tasks":[mixer,injection],
        "irrigation_zones":[],"zone_delivery_debt_changes":0}


def mixing_daily_accounting(executions, *, now, batch=None):
    """Charge each durable reservation once, including interrupted/unknown work.

    A reserved controller duration is not observed physical mixing time. Missing
    legacy duration evidence is unknown, never a fabricated zero or completion.
    The same projection is used by planning and the transaction-locked claim.
    """
    now = _aware(now); batch = batch or {}
    from modules.telemetry.rootline_mixer_reservations import project_mixer_sessions
    session_accounting = project_mixer_sessions(executions, now=now)
    day = now.astimezone(SAST).replace(hour=0, minute=0, second=0, microsecond=0)
    end = day + timedelta(days=1)
    groups = {}
    valid = True
    mixer_ids = {row.get("execution_id") for row in executions or []
        if isinstance(row, dict) and row.get("device_type") == "fertilizer_mixer"}
    for row in executions or []:
        if not isinstance(row, dict) or row.get("execution_id") not in mixer_ids:
            continue
        identity = str(row.get("execution_id") or "")
        if not identity:
            valid = False
            continue
        groups.setdefault(identity, []).append(row)
    reserved = completed = sessions = 0
    premix = None
    command_premix = None
    for rows in groups.values():
        from modules.telemetry.rootline_irrigation_execution_store import _verified_not_dispatched
        if any(_verified_not_dispatched(item, rows) for item in rows):
            continue
        claims = [row for row in rows if row.get("action") == "claim_auxiliary_before_on"]
        # Persisted proposals have no reservation or command duty yet. The
        # complete locked history also includes the candidate being admitted.
        if not claims and all(row.get("action") == "record_auxiliary_eligibility" for row in rows):
            continue
        row = claims[0] if claims else rows[-1]
        at = _time(row.get("claimed_at"))
        seconds = row.get("maximum_duration_seconds")
        if at is None or type(seconds) is not int or not 0 < seconds <= MAX_MIX_SECONDS:
            # Unknown historical work is relevant only if it could be today's.
            stamp = _time(row.get("completed_at"))
            if stamp is None or day <= stamp < end:
                valid = False
            continue
        overlap = max(0, int((min(at + timedelta(seconds=seconds), end)
            - max(at, day)).total_seconds()))
        reserved += 0 if row.get("execution_id") in session_accounting["child_execution_ids"] else overlap
        sessions += int(overlap > 0)
        done = next((item for item in reversed(rows)
            if item.get("control_completed") is True
            and item.get("shutdown_verified") is True
            and item.get("accounted_mixing_seconds") == seconds), None)
        from modules.telemetry.rootline_command_acceptance import terminal_matches_rows, program_completed
        commanded = next((item for item in reversed(rows)
            if program_completed(item)
            and item.get("command_accounted_mixing_seconds") == seconds
            and terminal_matches_rows(item, rows)), None)
        if commanded:
            stopped = _time(commanded["command_off_receipt"]["accepted_at"])
            disturbed = _time(batch.get("mixed_after"))
            if (overlap > 0 and stopped and disturbed and day <= stopped < end
                    and disturbed <= stopped <= now and commanded.get("batch_generation") == batch.get("batch_generation")):
                if command_premix is None or stopped > _time(command_premix["command_off_receipt"]["accepted_at"]):
                    command_premix = commanded
        if done:
            completed += overlap
            stopped = _time(done.get("completed_at"))
            disturbed = _time(batch.get("mixed_after"))
            if (overlap > 0 and stopped and disturbed
                    and day <= stopped < end and disturbed <= stopped <= now
                    and done.get("batch_generation") == batch.get("batch_generation")):
                if premix is None or stopped > _time(premix["completed_at"]):
                    premix = done
    reserved = max(reserved, session_accounting["session_reserved_microseconds"]/1_000_000)
    sessions = max(sessions, session_accounting["session_count"])
    return {**session_accounting, "reserved_seconds": reserved, "controller_completed_seconds": completed,
        "sessions": sessions, "history_valid": valid,
        "premix_verified": premix is not None, "premix_execution": premix,
        "premix_command_accepted": command_premix is not None, "command_premix_execution": command_premix}


def fertilizer_control_progress(context, *, now):
    """Verify timed clean-water postflow from current bound controller evidence.

    This proves the control sequence, not litres, nutrient dose or physical flow.
    It never delays the parent shutdown or grants another injection pulse.
    """
    context = context if isinstance(context, dict) else {}
    from modules.telemetry.rootline_command_acceptance import MODE, command_parent_ready, prior_pulse_closed
    if context.get("acceptance_mode") == MODE:
        prior = context.get("prior_pulse_shutdown_evidence") or {}
        stopped = _time(prior.get("observed_at"))
        if (context.get("completed_pulses") != _pulse_limit(context)
                or not _pulse_policy_compatible(context)
                or not command_parent_ready(context, now=now) or not prior_pulse_closed(context)
                or stopped is None or now-stopped < timedelta(seconds=MIN_FLUSH_SECONDS)):
            return {"completed": False, "status": "await_command_postflow"}
        material = {key: context.get(key) for key in ("zone_execution_id", "job_id", "job_sha256", "segment_identity", "batch_generation")}
        return {**material, "execution_id": "ROOTLINE-FERTILIZER-SEQUENCE-"+_digest(material)[:24].upper(),
            "completed": True, "status": "command_sequence_completed", "acceptance_mode": MODE,
            "pulse_count": _pulse_limit(context), "command_parent_execution": context["command_parent_execution"],
            "final_injector_off_evidence": deepcopy(prior), "physical_flow_verified": False,
            "delivered_volume": "Unavailable", "nutrient_dose": "Unknown"}
    output = context.get("zone_output_evidence") or {}
    prior = context.get("prior_pulse_shutdown_evidence") or {}
    observed = _time(output.get("observed_at")); stopped = _time(prior.get("observed_at"))
    identity = context.get("zone_execution_id")
    proven = (bool(identity) and context.get("completed_pulses") == _pulse_limit(context)
        and output.get("zone_execution_id") == identity and output.get("state") == "ON"
        and output.get("authoritative") is True and observed is not None
        and timedelta(0) <= now-observed <= timedelta(minutes=5)
        and prior.get("zone_execution_id") == identity and prior.get("shutdown_verified") is True
        and stopped is not None and observed-stopped >= timedelta(seconds=MIN_FLUSH_SECONDS))
    if not proven:
        return {"completed":False, "status":"await_verified_postflow"}
    material={key:context.get(key) for key in ("zone_execution_id","job_id","job_sha256",
        "segment_identity","batch_generation")}
    return {**material, "execution_id":"ROOTLINE-FERTILIZER-SEQUENCE-"+_digest(material)[:24].upper(),
        "completed":True, "status":"controller_sequence_completed", "pulse_count":_pulse_limit(context),
        "flush_control_evidence":deepcopy(output), "final_injector_off_evidence":deepcopy(prior),
        "delivered_volume":"Unavailable", "nutrient_dose":"Unknown", "physical_flow_verified":False}



def closed_fertilizer_history(rows, *, operating_date):
    """Select current operating-day parent chains from an already complete read.

    No discovery query or historical catch-up is introduced. Unsupported dates
    remain unaccounted; this projection grants no equipment authority.
    """
    from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS
    if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get("execution_id"), str)
            or not isinstance(r.get("action"), str) for r in rows):
        return []
    parents = {r.get("execution_id") for r in rows
        if r.get("action") == "claim_before_on" and r.get("operating_date") == operating_date
        and r.get("zone_id") in IRRIGATION_ZONE_IDS and isinstance(r.get("execution_id"), str)}
    children = {r.get("execution_id") for r in rows
        if r.get("zone_execution_id") in parents and isinstance(r.get("execution_id"), str)}
    return [r for r in rows if r.get("execution_id") in parents | children
        or r.get("action") == "record_fertilizer_sequence_completed" and r.get("zone_execution_id") in parents]


def closed_fertilizer_control_progress(rows, *, operating_date, zone_ids, now):
    """Receipt-derived terminal accounting; never fresh control/flow evidence."""
    from modules.telemetry.rootline_command_acceptance import (
        command_confirmed, terminal_matches_rows, program_completed, moment, INJECTOR_TARGET_V2)
    from modules.telemetry.rootline_owner_auxiliary_policy import valid_injection_policy
    from modules.telemetry.rootline_device_registry import commissioned_irrigation_contract
    if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get("execution_id"), str) for r in rows):
        return []
    groups = {}
    for row in rows:
        groups.setdefault(row["execution_id"], []).append(row)
    ignored = {"record_eligibility", "record_auxiliary_eligibility", "claim_notification", "record_notification_delivery", "record_notification_failure",
        "record_notification_ambiguous", "record_notification_projection_rejected", "claim_notification_recovery_epoch"}
    binding = ("device_id", "channel", "claimed_at", "primary_stop_deadline", "job_id", "job_sha256",
        "segment_identity", "zone_id", "zone_execution_id", "auxiliary_device_id", "batch_generation",
        "pulse_number", "phase_number", "injection_policy", "injector_target", "acceptance_mode")
    def closed(chain, parent=False):
        terminal_action = "record_completed" if parent else "record_auxiliary_completed"
        claim_action = "claim_before_on" if parent else "claim_auxiliary_before_on"
        terminals = [r for r in chain if r.get("action") == terminal_action]
        claims = [r for r in chain if r.get("action") == claim_action]
        if len(terminals) != 1 or len(claims) != 1:
            return None
        terminal = terminals[0]
        if (not terminal_matches_rows(terminal, chain) or not program_completed(terminal)
                or not all(command_confirmed(terminal.get("command_"+state.lower()+"_receipt"), terminal, state) for state in ("ON", "OFF"))):
            return None
        if any(any(r.get(k) is not None and r[k] != terminal.get(k) for k in binding) for r in chain):
            return None
        if any(r.get("controller_contradiction") or r.get("manual_intervention") for r in chain):
            return None
        allowed = ({"claim_before_on", "claim_irrigation_dispatch", "record_on_outcome", "mark_active",
            "mark_stopping", "claim_off_attempt", "record_off_outcome", "record_completed"} if parent else
            {"claim_auxiliary_before_on", "claim_auxiliary_dispatch", "record_auxiliary_on_outcome",
             "mark_auxiliary_active", "claim_auxiliary_off_attempt", "record_auxiliary_off_outcome",
             "record_auxiliary_control_pulse_stopped", "record_auxiliary_completed"})
        if any(r.get("action") not in allowed | ignored for r in chain):
            return None
        index = chain.index(terminal)
        if any(r.get("action") not in ignored for r in chain[index+1:]):
            return None
        on = terminal["command_on_receipt"]; off = terminal["command_off_receipt"]
        for r in chain:
            if (r.get("on_outcome") is not None and r["on_outcome"] != on
                    or r.get("command_on_receipt") is not None and r["command_on_receipt"] != on
                    or r.get("command_off_receipt") is not None and r["command_off_receipt"] != off):
                return None
        on_action = "record_on_outcome" if parent else "record_auxiliary_on_outcome"
        off_action = "record_off_outcome" if parent else "record_auxiliary_off_outcome"
        off_claim_action = "claim_off_attempt" if parent else "claim_auxiliary_off_attempt"
        on_positions = [i for i, r in enumerate(chain) if r.get("action") == on_action and r.get("on_outcome") == on]
        off_positions = [i for i, r in enumerate(chain) if r.get("action") == off_action and r.get("outcome") == off]
        off_claims = [(i, r) for i, r in enumerate(chain) if r.get("action") == off_claim_action]
        if (len(on_positions) != 1 or len(off_positions) != 1 or not off_claims
                or not chain.index(claims[0]) < on_positions[0] < off_claims[-1][0] < off_positions[0] < index):
            return None
        attempt = off_claims[-1][1].get("attempt")
        if type(attempt) is not int or attempt < 1 or off.get("idempotency_key") != terminal["execution_id"]+":OFF:"+str(attempt):
            return None
        start, stop, claimed = moment(on.get("accepted_at")), moment(off.get("accepted_at")), moment(terminal.get("claimed_at"))
        return terminal if all(t is not None for t in (claimed, start, stop)) and claimed <= start < stop <= now else None
    from modules.telemetry.rootline_irrigation_execution_store import _verified_not_dispatched
    result = []
    for identity, chain in groups.items():
        claims = [r for r in chain if r.get("action") == "claim_before_on"]
        if len(claims) != 1 or claims[0].get("operating_date") != operating_date or claims[0].get("zone_id") not in zone_ids:
            continue
        parent = closed(chain, True)
        if parent is None or not all(isinstance(parent.get(k), str) and parent[k] for k in ("job_id", "job_sha256", "segment_identity")):
            continue
        contract = commissioned_irrigation_contract(parent["zone_id"])
        if any(parent.get(k) != contract[k] for k in ("device_id", "channel")):
            continue
        child_groups = [g for g in groups.values() if any(r.get("zone_execution_id") == identity
            and r.get("action") != "record_fertilizer_sequence_completed" for r in g)]
        child_groups = [g for g in child_groups if not any(_verified_not_dispatched(r, rows) for r in g)]
        children = [closed(g) for g in child_groups]
        if not children or any(c is None for c in children):
            continue
        policy = children[0].get("injection_policy")
        if not valid_injection_policy(policy) or parent["zone_id"] not in policy["zone_ids"]:
            continue
        count = _pulse_limit({"injection_policy": policy, "planned_runtime_seconds": parent.get("planned_runtime_seconds")})
        if len(children) != count or any(type(c.get("pulse_number")) is not int for c in children):
            continue
        children.sort(key=lambda c: c["pulse_number"])
        batch = children[0].get("batch_generation")
        if not isinstance(batch, str) or not batch or [c["pulse_number"] for c in children] != list(range(1, count+1)):
            continue
        if any(c.get("injector_timing_contract") != INJECTOR_TARGET_V2
                or c.get("auxiliary_device_id") != "FERTILIZER-INJECTION-CH1" or c.get("injection_policy") != policy
                or c.get("batch_generation") != batch or c.get("zone_execution_id") != identity
                or any(c.get(k) != parent.get(k) for k in ("job_id", "job_sha256", "segment_identity", "zone_id")) for c in children):
            continue
        parent_start = moment(parent["command_on_receipt"]["accepted_at"])
        previous = None
        valid = True
        for c in children:
            start = moment(c["command_on_receipt"]["accepted_at"])
            stop = moment(c["command_off_receipt"]["accepted_at"])
            phase_start = parent_start + timedelta(seconds=((c["pulse_number"]-1)//policy["pulses_per_60_minutes"])*3600)
            if (start-phase_start < timedelta(seconds=MIN_PREFLOW_SECONDS)
                    or previous is not None and start-previous < timedelta(seconds=MIN_PULSE_SPACING_SECONDS)):
                valid = False
            previous = stop
        parent_stop = moment(parent["command_off_receipt"]["accepted_at"])
        if not valid or parent_stop-previous < timedelta(seconds=MIN_FLUSH_SECONDS):
            continue
        material = {"zone_execution_id": identity, **{k: parent[k] for k in ("job_id", "job_sha256", "segment_identity")}, "batch_generation": batch}
        summary = {**material, "execution_id": "ROOTLINE-FERTILIZER-SEQUENCE-"+_digest(material)[:24].upper(),
            "completed": True, "status": "command_sequence_completed", "acceptance_mode": "command_accepted",
            "completion_contract": "rootline_closed_fertilizer_sequence.v1", "pulse_count": count,
            "command_parent_execution": parent, "completed_injection_executions": children,
            "final_injector_off_evidence": {"observed_at": previous.isoformat(), "zone_execution_id": identity,
                "command_execution": children[-1], "shutdown_verified": False},
            "physical_flow_verified": False, "delivered_volume": "Unavailable", "nutrient_dose": "Unknown"}
        def equivalent_completion(row):
            from modules.telemetry.rootline_irrigation_execution_store import _event_id
            if row.get("event_id") is not None and row["event_id"] != _event_id("record_fertilizer_sequence_completed", row):
                return False
            body = {k: v for k, v in row.items() if k not in {"action", "event_id"}}
            if body == summary:
                return True
            # The earlier live-postflow writer used the same deterministic ID.
            # Recognize its exact packet only after the complete closed chain
            # above proves every pulse, binding, gap and final flush.
            if not row.get("event_id") or "completion_contract" in body or "completed_injection_executions" in body:
                return False
            active = body.get("command_parent_execution")
            if (not isinstance(active, dict) or active.get("action") != "mark_active"
                    or active.get("state") != "Active" or active not in chain
                    or active.get("command_on_receipt") != parent["command_on_receipt"]):
                return False
            legacy = {k: v for k, v in summary.items()
                if k not in {"completion_contract", "completed_injection_executions"}}
            legacy["command_parent_execution"] = active
            return body == legacy
        existing = [r for r in rows if r.get("action") == "record_fertilizer_sequence_completed"
            and r.get("execution_id") == summary["execution_id"]]
        if not existing or not all(equivalent_completion(r) for r in existing):
            result.append(summary)
    return result

def auxiliary_notification_projection(*, fertilizer_included=False, batch=None,
                                      previous_batch_work_item_key=None):
    batch=batch if isinstance(batch,dict) else {}
    work=batch.get("monday_work_item") if isinstance(batch.get("monday_work_item"),dict) else {}
    reminder=bool(work.get("emit") and work.get("deduplication_key")!=previous_batch_work_item_key)
    return {"daily_plan_fertilizer_status":("Fertilizer included"
            if fertilizer_included else "Fertilizer unavailable; irrigation continues"),
        "emit_monday_batch_reminder":reminder,
        "batch_reminder_identity":work.get("deduplication_key") if reminder else None,
        "mixing_notifications":["Started","Completed"],
        "irrigation_lifecycle_annotation":"Fertilizer Included" if fertilizer_included else None,
        "uncertain_shutdown_notification":"Intervention",
        "unchanged_auxiliary_tasks_silent":True,"telegram_send_performed":False}


def build_auxiliary_eligibility(*, task, safety, context, flags=None, now=None,
                                _provider_preflight=False):
    now=_aware(now or datetime.now(timezone.utc)); flags=flags or {}
    if (not isinstance(task,dict) or not isinstance(context,dict)
            or (not _provider_preflight and not isinstance(safety,dict))):
        return _ineligible("auxiliary_context_incomplete")
    identity=str(task.get("auxiliary_device_id") or ""); contract=get_device_contract(identity)
    if not contract or contract["collection"]!="irrigation_auxiliary_devices":
        return _ineligible("auxiliary_device_not_registered")
    if flags.get(contract["authority_flag"]) is not True:
        return _ineligible("auxiliary_authority_disabled")
    if context.get("prior_shutdown_unverified") is True or context.get("fertilizer_exception"):
        return _ineligible("fertilizer_exception_or_shutdown_unverified")
    device_type=contract["device_type"]
    if device_type=="fertilizer_injection_valve":
        reason=_injection_gate(context,now)
        runtime=_injection_seconds(context)
    else:
        runtime=int(task.get("planned_seconds") or 0)
        reason=_mixing_gate(context,now,runtime=runtime)
    if reason: return _ineligible(reason)
    generation=str(context.get("plan_generation") or "")
    if not generation: return _ineligible("plan_generation_missing")
    if _provider_preflight:
        return {**_ineligible("provider_read_required"), "provider_read_required": True}
    scheduled = timed_control_enabled()
    if not _safe(contract,safety,now,scheduled=scheduled): return _ineligible("auxiliary_safety_unproven")
    material={"contract_version":("rootline_auxiliary_eligibility.v2" if scheduled else ELIGIBILITY_CONTRACT),
        **({"stop_mode":"scheduled"} if scheduled else {}),"device_contract_sha256":
        contract["contract_sha256"],"auxiliary_device_id":identity,
        "device_type":device_type,"device_id":contract["device_id"],
        "channel":contract["channel"],"on_event":contract["on_event"],
        "off_event":contract["off_event"],"maximum_duration_seconds":runtime,
        "plan_generation":generation,"controller_safety_generation":
        (safety["scheduled_generation"] if scheduled else safety["controller_safety_generation"]),"provider_output_state":safety["output_state"],
        "decision_at":now.isoformat(),"expires_at":(now+timedelta(minutes=5)).isoformat(),
        "single_use":True,"simultaneous_with_other_auxiliary":False}
    if device_type == "fertilizer_mixer":
        material["batch_generation"] = context.get("batch_generation")
        if context.get("owner_energy_policy_sha256") is not None:
            material["owner_energy_policy_sha256"] = context["owner_energy_policy_sha256"]
        from modules.telemetry.rootline_command_acceptance import enabled as command_mode_enabled
        if scheduled and command_mode_enabled():
            from modules.telemetry.rootline_mixer_reservations import session_for_context
            material["mixer_session"] = deepcopy(session_for_context(context, now=now))
    if device_type=="fertilizer_injection_valve":
        if not scheduled:
            material["physical_commissioning_generation"] = safety["physical_commissioning_generation"]
        if context.get("injection_policy") is not None:
            material["injection_policy"] = deepcopy(context["injection_policy"])
        start_evidence=context["zone_start_evidence"]
        output_evidence=context["zone_output_evidence"]
        from modules.telemetry.rootline_command_acceptance import MODE
        command_context = context.get("acceptance_mode") == MODE
        if command_context:
            parent = context["command_parent_execution"]
            start_evidence = {"evidence_id": parent["command_on_receipt"]["receipt_sha256"],
                "observed_at": parent["command_on_receipt"]["accepted_at"]}
            route = output_evidence.get("command_route") or output_evidence
            output_evidence = {"evidence_id": route["response_digest"], "observed_at": route["route_checked_at"]}
        material.update({"zone_id":context["active_zone_ids"][0],
            "job_id":context["job_id"],"job_sha256":context["job_sha256"],
            "segment_identity":context["segment_identity"],
            "zone_execution_id":context["zone_execution_id"],
            "pulse_number":_next_pulse_index(context,now)+1,
            **({"phase_number":_next_pulse_index(context,now)//_per_hour(context)+1} if scheduled else {}),
            "batch_generation":context.get("batch_generation") or
                "explicit_owner_time_programme",
            "zone_start_evidence_id":start_evidence["evidence_id"],
            "zone_started_at":_time(start_evidence["observed_at"]).isoformat(),
            "zone_output_evidence_id":output_evidence["evidence_id"],
            "zone_output_observed_at":_time(output_evidence["observed_at"]).isoformat(),
            "irrigation_stop_deadline":_time(context["irrigation_stop_deadline"]).isoformat(),
            "prior_pulse_shutdown_evidence_id":(context.get(
                "prior_pulse_shutdown_evidence") or {}).get("evidence_id") if not command_context else (((context.get("prior_pulse_shutdown_evidence") or {}).get("command_execution") or {}).get("command_off_receipt") or {}).get("receipt_sha256"),
            "prior_pulse_shutdown_observed_at":(_time((context.get(
                "prior_pulse_shutdown_evidence") or {}).get("observed_at")).isoformat()
                if _time((context.get("prior_pulse_shutdown_evidence") or {}).get(
                    "observed_at")) else None)})
    from modules.telemetry.rootline_command_acceptance import enabled, MODE
    if enabled() and (safety.get("command_route") or {}).get("acceptance_mode") == MODE:
        material["acceptance_mode"] = MODE
    digest=_digest(material)
    return {"eligible":True,"status":"auxiliary_execution_eligible",
        "eligibility_id":"ROOTLINE-AUX-ELIGIBILITY-"+digest[:24].upper(),
        "execution_id":"ROOTLINE-AUX-EXECUTION-"+digest[:24].upper(),
        "consumption_key":(_mixer_consumption_key(material) if material.get("mixer_session") else "ROOTLINE-AUX-CONSUME-"+_digest({
            "plan":generation,"job":material.get("job_id"),
            "job_sha256":material.get("job_sha256"),
            "segment":material.get("segment_identity"),"device":identity,
            "pulse":material.get("pulse_number",1)})[:24].upper()),
        "eligibility_sha256":digest,"command_authority":True,"hardware_control":True,
        **material}


def validate_auxiliary_eligibility(value, *, now=None):
    now=_aware(now or datetime.now(timezone.utc))
    if not isinstance(value,dict) or value.get("eligible") is not True: return None
    excluded={"eligible","status","eligibility_id","execution_id","consumption_key",
              "eligibility_sha256","command_authority","hardware_control"}
    material={key:item for key,item in value.items() if key not in excluded}
    digest=_digest(material)
    contract=get_device_contract(value.get("auxiliary_device_id"))
    expected_consumption=(_mixer_consumption_key(value) if value.get("mixer_session") else "ROOTLINE-AUX-CONSUME-"+_digest({
        "plan":value.get("plan_generation"),"job":value.get("job_id"),
        "job_sha256":value.get("job_sha256"),
        "segment":value.get("segment_identity"),"device":value.get("auxiliary_device_id"),
        "pulse":value.get("pulse_number",1)})[:24].upper())
    if value.get("mixer_session") is not None:
        from modules.telemetry.rootline_mixer_reservations import session_shape
        from modules.telemetry.rootline_command_acceptance import MODE
        if (value.get("device_type") != "fertilizer_mixer" or value.get("stop_mode") != "scheduled"
                or value.get("acceptance_mode") != MODE
                or not session_shape(value["mixer_session"], now=now, duration=value.get("maximum_duration_seconds"))):
            return None
    if value.get("injection_policy") is not None:
        from modules.telemetry.rootline_owner_auxiliary_policy import valid_injection_policy
        if (not valid_injection_policy(value["injection_policy"])
                or value.get("stop_mode") != "scheduled" or value.get("acceptance_mode") != "command_accepted"
                or value.get("zone_id") not in value["injection_policy"]["zone_ids"]):
            return None
    expected_runtime=(_injection_seconds(value) if value.get("device_type")==
                      "fertilizer_injection_valve" else int(value.get(
                          "maximum_duration_seconds") or 0))
    if (not contract or value.get("contract_version")!=("rootline_auxiliary_eligibility.v2"
                if value.get("stop_mode")=="scheduled" else ELIGIBILITY_CONTRACT)
            or value.get("eligibility_sha256")!=digest
            or value.get("eligibility_id")!="ROOTLINE-AUX-ELIGIBILITY-"+digest[:24].upper()
            or value.get("execution_id")!="ROOTLINE-AUX-EXECUTION-"+digest[:24].upper()
            or value.get("command_authority") is not True
            or value.get("hardware_control") is not True
            or value.get("single_use") is not True
            or value.get("simultaneous_with_other_auxiliary") is not False
            or value.get("consumption_key")!=expected_consumption
            or value.get("device_contract_sha256")!=contract.get("contract_sha256")
            or value.get("device_id")!=contract.get("device_id")
            or value.get("channel")!=contract.get("channel")
            or value.get("on_event")!=contract.get("on_event")
            or value.get("off_event")!=contract.get("off_event")
            or not 1 <= expected_runtime <= (600 if value.get(
                "device_type")=="fertilizer_injection_valve" else MAX_MIX_SECONDS)
            or value.get("maximum_duration_seconds")!=expected_runtime): return None
    if value.get("stop_mode")=="scheduled" and value.get("device_type")=="fertilizer_injection_valve":
        pulse=value.get("pulse_number")
        if (type(pulse) is not int or not 1<=pulse<=_per_hour(value)*2
                or value.get("phase_number")!=(pulse-1)//_per_hour(value)+1):
            return None
    decision=_time(value.get("decision_at")); expires=_time(value.get("expires_at"))
    return value if decision and expires and decision<=now<=expires else None


def revalidate_auxiliary_execution_edge(artifact, *, current_context, current_safety, now=None):
    """Revalidate changing evidence immediately before an auxiliary ON edge."""
    now=_aware(now or datetime.now(timezone.utc))
    value=validate_auxiliary_eligibility(artifact,now=now)
    if not value or not isinstance(current_context,dict) or not isinstance(current_safety,dict):
        return False
    contract=get_device_contract(value["auxiliary_device_id"])
    scheduled=value.get("stop_mode")=="scheduled"
    if not contract or not _safe(contract,current_safety,now,scheduled=scheduled):
        return False
    if (current_safety.get("scheduled_generation") if scheduled else current_safety.get("controller_safety_generation"))!=value.get(
            "controller_safety_generation"):
        return False
    if value["device_type"]=="fertilizer_injection_valve":
        if not scheduled and (not value.get("physical_commissioning_generation") or
                current_safety.get("physical_commissioning_generation") !=
                value["physical_commissioning_generation"]):
            return False
        if current_context.get("injection_policy") != value.get("injection_policy"):
            return False
        if (current_context.get("job_id")!=value.get("job_id")
                or current_context.get("job_sha256")!=value.get("job_sha256")
                or current_context.get("segment_identity")!=value.get("segment_identity")
                or current_context.get("zone_execution_id")!=value.get("zone_execution_id")
                or current_context.get("active_zone_ids")!=[value.get("zone_id")]
                or _time(current_context.get("irrigation_stop_deadline"))!=
                    _time(value.get("irrigation_stop_deadline"))):
            return False
        if scheduled and (value.get("pulse_number")!=_next_pulse_index(current_context,now)+1
                or value.get("phase_number")!=_next_pulse_index(current_context,now)//_per_hour(current_context)+1):
            return False
        from modules.telemetry.rootline_command_acceptance import MODE, command_parent_ready, prior_pulse_closed
        command_mode = value.get("acceptance_mode") == MODE
        output=current_context.get("zone_output_evidence") or {}
        if command_mode:
            if not command_parent_ready(current_context, now=now):
                return False
        elif (output.get("zone_execution_id")!=value.get("zone_execution_id") or output.get("state")!="ON"):
            return False
        prior=current_context.get("prior_pulse_shutdown_evidence") or {}
        pulse_index=int(value.get("pulse_number") or 0)-1
        requires_prior = (pulse_index % _per_hour(current_context) > 0 if scheduled else pulse_index > 0)
        known_prior = bool(current_context.get("completed_pulse_numbers")) or bool(current_context.get("completed_pulses"))
        if requires_prior or known_prior or prior or value.get("prior_pulse_shutdown_evidence_id"):
            prior_id = (((prior.get("command_execution") or {}).get("command_off_receipt") or {}).get("receipt_sha256")
                if command_mode else prior.get("evidence_id"))
            if (prior_id!=value.get("prior_pulse_shutdown_evidence_id")
                    or (command_mode and not prior_pulse_closed(current_context))):
                return False
        return _injection_gate(current_context,now) is None
    if value.get("mixer_session") is not None:
        from modules.telemetry.rootline_mixer_reservations import session_for_context
        if value["mixer_session"] != session_for_context(current_context, now=now):
            return False
    return _mixing_gate(current_context,now,
        runtime=int(value.get("maximum_duration_seconds") or 0)) is None


def scheduled_injections_outstanding(context, *, now):
    """Reserve no new resource: defer optional mixing during a live programme."""
    from modules.telemetry.rootline_command_acceptance import command_parent_ready
    from modules.telemetry.rootline_owner_auxiliary_policy import valid_injection_policy
    if (not isinstance(context, dict) or context.get("stop_mode") != "scheduled"
            or context.get("fertilizer_needed") is not True
            or not command_parent_ready(context, now=now, require_route=False)):
        return False
    cutoff = _time(context.get("fertilizer_history_complete_through"), require_aware=True)
    deadline = _time(context.get("irrigation_stop_deadline"), require_aware=True)
    if (cutoff is None or not timedelta(0) <= now-cutoff <= timedelta(minutes=5)
            or deadline is None or now >= deadline):
        return False
    policy = context.get("injection_policy")
    if policy is not None and not valid_injection_policy(policy):
        return False
    allowed = policy["zone_ids"] if policy is not None else ("B12345", "C12345")
    zones = context.get("active_zone_ids") or []
    if len(zones) != 1 or zones[0] not in allowed:
        return False
    limit = _pulse_limit(context)
    numbers = context.get("completed_pulse_numbers")
    if isinstance(numbers, list):
        completed = len({n for n in numbers if type(n) is int and 1 <= n <= limit})
    else:
        completed = context.get("completed_pulses")
        if type(completed) is not int or completed < 0:
            return False
    return limit > completed


def _injection_gate(context,now,*,require_output=True):
    from modules.telemetry.rootline_command_acceptance import MODE, command_parent_ready, prior_pulse_closed
    command_mode = context.get("acceptance_mode") == MODE
    if command_mode and not command_parent_ready(context, now=now, require_route=require_output):
        return "active_parent_command_unproven"
    zones=context.get("active_zone_ids") if isinstance(context.get("active_zone_ids"),list) else []
    policy = context.get("injection_policy")
    from modules.telemetry.rootline_owner_auxiliary_policy import valid_injection_policy
    if policy is not None and not valid_injection_policy(policy):
        return "injection_policy_invalid"
    if not _pulse_policy_compatible(context):
        return "injection_count_changed_during_parent"
    pulse=_next_pulse_index(context,now)
    if (not str(context.get("job_id") or "").startswith("ROOTLINE-IRRIGATION-JOB-")
            or len(str(context.get("job_sha256") or "")) != 64
            or not str(context.get("segment_identity") or "").startswith(
                "ROOTLINE-JOB-SEGMENT-")):
        return "irrigation_job_binding_incomplete"
    from modules.telemetry.rootline_owner_auxiliary_policy import valid_injection_policy
    policy = context.get("injection_policy")
    if policy is not None and (not valid_injection_policy(policy) or not command_mode or context.get("stop_mode") != "scheduled"):
        return "injection_policy_invalid"
    allowed = policy["zone_ids"] if policy is not None else ("B12345", "C12345")
    if len(zones)!=1 or zones[0] not in allowed: return "exactly_one_bc_zone_required"
    start=context.get("zone_start_evidence") if isinstance(
        context.get("zone_start_evidence"),dict) else {}
    output=context.get("zone_output_evidence") if isinstance(
        context.get("zone_output_evidence"),dict) else {}
    start_at=_time(start.get("observed_at"));output_at=_time(output.get("observed_at"))
    if ((not command_mode and not start.get("evidence_id")) or start.get("zone_execution_id")!=
            context.get("zone_execution_id") or start_at is None):
        return "clean_water_preflow_incomplete"
    if require_output and not command_mode and (not output.get("evidence_id") or output.get("zone_execution_id")!=
            context.get("zone_execution_id") or output.get("state")!="ON"
            or output_at is None or not timedelta(0)<=now-output_at<=timedelta(minutes=5)):
        return "active_zone_unverified"
    from modules.telemetry.rootline_ifttt_transport import irrigation_dependency_verified
    binding = get_device_contract(zones[0])
    if (context.get("zone_device_id") != binding["device_id"]
            or type(context.get("zone_channel")) is not int
            or context["zone_channel"] != binding["channel"]
            or (require_output and not command_mode and not irrigation_dependency_verified(output,
                device_id=binding["device_id"], channel=binding["channel"], now=now))):
        return "active_irrigation_outputs_unverified"
    phase_start=start_at + timedelta(seconds=(pulse//_per_hour(context))*3600 if context.get("stop_mode")=="scheduled" else 0)
    if now-phase_start<timedelta(seconds=MIN_PREFLOW_SECONDS):
        return "clean_water_preflow_incomplete"
    complete_at = _time(context.get("fertilizer_history_complete_through"), require_aware=True)
    if (complete_at is None or not timedelta(0) <= now-complete_at <= timedelta(minutes=5)
            or complete_at.astimezone(SAST).date() != now.astimezone(SAST).date()):
        return "current_day_fertilizer_history_incomplete"
    # Owner3 December temporarily makes mixing independent of injection.
    # Keep batch/history, parent, preflow, spacing, flush and shared-pump gates;
    # missing premix is neither a hold nor invented mixing credit.
    if not 0 <= pulse < _pulse_limit(context): return ("pulse_limit_reached" if context.get("stop_mode")=="scheduled" else "two_pulse_limit_reached")
    prior=context.get("prior_pulse_shutdown_evidence") if isinstance(
        context.get("prior_pulse_shutdown_evidence"),dict) else {}
    prior_at=_time(prior.get("observed_at"))
    if (pulse%_per_hour(context)>0 or bool(prior)) and ((not prior_pulse_closed(context) if command_mode else (not prior.get("evidence_id") or prior.get("shutdown_verified") is not True))
            or prior.get("zone_execution_id")!=context.get("zone_execution_id")
            or prior_at is None or now-prior_at<timedelta(seconds=MIN_PULSE_SPACING_SECONDS)):
        return "pulse_spacing_incomplete"
    remaining = _per_hour(context) - pulse % _per_hour(context)
    required = remaining * _injection_seconds(context) + (remaining - 1) * MIN_PULSE_SPACING_SECONDS + MIN_FLUSH_SECONDS
    stop_at=_time(context.get("irrigation_stop_deadline"))
    if stop_at and context.get("stop_mode")=="scheduled":
        stop_at=min(stop_at,phase_start+timedelta(seconds=3600))
    if stop_at is None or stop_at-now<timedelta(seconds=required):
        return "clean_water_flush_window_incomplete"
    if not context.get("batch_generation") and context.get("explicit_owner_time_programme") is not True:
        return "batch_or_owner_programme_required"
    if context.get("fertilizer_needed") is not True:
        return "current_fertilizer_need_unproven"
    return None


def _mixing_gate(context,now,*,runtime):
    if not 1 <= int(runtime or 0) <= MAX_MIX_SECONDS:
        return "planned_mixing_runtime_invalid"
    complete_at=_time(context.get("mixing_history_complete_through"))
    if (complete_at is None or not timedelta(0)<=now-complete_at<=timedelta(minutes=5)
            or complete_at.astimezone(SAST).date() != now.astimezone(SAST).date()):
        return "mixing_history_incomplete"
    if context.get("mixing_history_valid") is not True:
        return "mixing_history_incomplete"
    used=float(context.get("reserved_mixing_seconds_today") or 0) / 60
    if int(context.get("verified_mixing_sessions_today") or 0)>=6:
        return "daily_mixing_session_cap_reached"
    from modules.telemetry.rootline_command_acceptance import enabled as command_mode_enabled
    if command_mode_enabled() and timed_control_enabled():
        from modules.telemetry.rootline_mixer_reservations import session_for_context, session_shape
        from modules.telemetry.rootline_cycle_budget import ON_START_WINDOW_SECONDS
        if runtime <= ON_START_WINDOW_SECONDS:
            return "mixing_runtime_below_dispatch_window"
        session = session_for_context(context, now=now)
        if not session_shape(session, now=now, duration=runtime):
            return "mixing_session_unavailable"
        midnight = now.astimezone(SAST).replace(hour=0, minute=0, second=0, microsecond=0)+timedelta(days=1)
        if now+timedelta(seconds=runtime) > midnight:
            return "mixing_session_operating_day_exceeded"
        if session["kind"] != "continuation" and used+int(runtime)/60>MAX_DAILY_MIX_MINUTES:
            return "daily_mixing_cap_reached"
    elif used+int(runtime)/60>MAX_DAILY_MIX_MINUTES: return "daily_mixing_cap_reached"
    if context.get("power_suitable") is not True and context.get("mixing_urgent") is not True:
        return "low_power_mix_deferred"
    return None


def injection_parent_read_due(context, *, now):
    from modules.telemetry.rootline_command_acceptance import MODE, prior_pulse_closed
    """Existing pulse prerequisites or the due final flush require fresh ON."""
    if not isinstance(context, dict) or context.get("controller_sequence_completed") is True:
        return False
    if _injection_gate(context, now, require_output=False) is None:
        return True
    prior = context.get("prior_pulse_shutdown_evidence") or {}
    stopped = _time(prior.get("observed_at"))
    deadline = _time(context.get("irrigation_stop_deadline"))
    return (context.get("completed_pulses") == _pulse_limit(context)
        and _pulse_policy_compatible(context)
        and bool(context.get("zone_execution_id"))
        and prior.get("zone_execution_id") == context["zone_execution_id"]
        and (prior.get("shutdown_verified") is True or (context.get("acceptance_mode") == MODE and prior_pulse_closed(context))) and stopped is not None
        and now-stopped >= timedelta(seconds=MIN_FLUSH_SECONDS)
        and deadline is not None and now < deadline)


def injection_preparation_observation(context, *, now, admission_token):
    """One invocation-bound optional attempt; final command proof stays fresh."""
    from modules.telemetry.rootline_ewelink_request_budget import optional_observation, RequestBudgetUnavailable
    if not injection_parent_read_due(context, now=now):
        raise RequestBudgetUnavailable("injection_preparation_not_due")
    pulse = _next_pulse_index(context, now)
    final_flush = context.get("completed_pulses") == _pulse_limit(context)
    deadline = _time(context.get("irrigation_stop_deadline"))
    if not final_flush:
        start = _time((context.get("zone_start_evidence") or {}).get("observed_at"))
        if context.get("stop_mode") == "scheduled":
            deadline = min(deadline, start+timedelta(seconds=(pulse//_per_hour(context)+1)*3600))
        remaining = _per_hour(context) - pulse % _per_hour(context)
        required = remaining * _injection_seconds(context) + (remaining - 1) * MIN_PULSE_SPACING_SECONDS + MIN_FLUSH_SECONDS
        deadline -= timedelta(seconds=required)
    return optional_observation("final_flush" if final_flush else "pulse_preparation",
        binding={"zone_execution_id": context.get("zone_execution_id"),
            "provider_account_binding": "ewelink_owner_account",
            "device_id": "100204d497", "channel": 1,
            **({} if final_flush else {"phase_number": pulse//_per_hour(context)+1, "pulse_number": pulse+1})},
        last_read_at=deadline.isoformat(), admission_token=admission_token)


def _next_pulse_index(context,now):
    if context.get("stop_mode")!="scheduled":
        return int(context.get("completed_pulses") or 0)
    start=_time((context.get("zone_start_evidence") or {}).get("observed_at"))
    if start is None: return -1
    phase=max(0,int((now-start).total_seconds())//3600)
    done=context.get("consumed_pulse_numbers", context.get("completed_pulse_numbers"))
    if not isinstance(done,list): done=list(range(1,int(context.get("completed_pulses") or 0)+1))
    for index in range(phase*_per_hour(context),min((phase+1)*_per_hour(context),_pulse_limit(context))):
        if index+1 not in done: return index
    return _pulse_limit(context)


def _pulse_policy_compatible(context):
    # Pulse ordinals are immutable canonical ownership keys. Changing their
    # per-hour interpretation during one parent could admit extra pulses.
    prior = (context.get("prior_pulse_shutdown_evidence") or {}).get("command_execution") or {}
    if not prior:
        return True
    previous = prior.get("injection_policy")
    previous_count = previous.get("pulses_per_60_minutes") if isinstance(previous, dict) else 2
    return previous_count == _per_hour(context)


def _injection_seconds(context):
    policy = context.get("injection_policy")
    return policy["pulse_seconds"] if isinstance(policy, dict) else INJECTION_SECONDS


def _per_hour(context):
    policy = context.get("injection_policy")
    return policy["pulses_per_60_minutes"] if isinstance(policy, dict) else 2


def _pulse_limit(context):
    if context.get("injection_policy") is not None:
        return _per_hour(context) * (2 if int(context.get("planned_runtime_seconds") or 0) > 3600 else 1)
    existing = 4 if context.get("stop_mode")=="scheduled" and int(context.get("planned_runtime_seconds") or 0)>3600 else 2
    owner = context.get("owner_injection_pulse_limit", existing)
    return min(existing, owner) if type(owner) is int and 1 <= owner <= 4 else 0


def _safe(contract,safety,now,*,scheduled=False):
    from modules.telemetry.rootline_command_acceptance import enabled, route_valid
    if scheduled and enabled() and route_valid(safety, device_id=contract["device_id"], channel=contract["channel"], now=now):
        return True
    observed=_time(safety.get("observed_at"))
    if scheduled:
        return (safety.get("scheduled_authoritative") is True
            and bool(safety.get("scheduled_generation"))
            and safety.get("device_id")==contract["device_id"]
            and safety.get("channel")==contract["channel"]
            and safety.get("output_state")=="OFF" and bool(safety.get("response_digest"))
            and observed is not None and timedelta(0)<=now-observed<=timedelta(minutes=5))
    return (safety.get("authoritative") is True and bool(safety.get("response_digest"))
        and safety.get("device_id")==contract["device_id"]
        and safety.get("channel")==contract["channel"] and safety.get("output_state")=="OFF"
        and safety.get("native_inching_enabled") is True
        and int(safety.get("native_inching_seconds") or 0)==contract["native_fail_stop_seconds"]
        and safety.get("power_restoration_state")=="OFF"
        and safety.get("schedules_enabled") is False and safety.get("timers_enabled") is False
        and safety.get("scenes_enabled") is False and safety.get("interlock_enabled") is False
        and bool(safety.get("controller_safety_generation"))
        and bool(safety.get("physical_commissioning_generation"))
        and safety.get("commissioned") is True and observed is not None
        and timedelta(0)<=now-observed<=timedelta(minutes=5)
    )


def _ineligible(status):
    return {"eligible":False,"status":status,"command_authority":False,"hardware_control":False}


def _time(value, *, require_aware=False):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z","+00:00"))
        if require_aware and parsed.utcoffset() is None:
            return None
        return _aware(parsed)
    except (TypeError,ValueError):return None


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _digest(value):
    return sha256(json.dumps(value,sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()


def _mixer_consumption_key(value):
    from modules.telemetry.rootline_mixer_reservations import session_key
    return session_key(value["mixer_session"])
