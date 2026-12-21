"""Runtime adapter that lets CHARLIE supervise CORE without bypassing authority."""

from __future__ import annotations

import os
import hashlib
import json
import re
import logging
from threading import Event, Lock, Thread
from time import monotonic
from datetime import datetime
from uuid import uuid4

from modules.charlie import INTAKE_EXECUTION_MODE

from modules.charlie.manager_dependency_intake import consume_manager_dependencies
from modules.charlie.block_adjudication import adjudicate_block
from modules.charlie.delegated_governance import delegated_review_assessment, queue_candidate_assessment
from modules.charlie.executive_control import build_executive_cycle
from modules.charlie.executive_store import (
    complete_control_command,
    load_executive_context,
    load_manager_dependency_policy,
    queue_outbox,
    record_control_command,
    upsert_recovery_case,
)
from modules.charlie.mission_store import get_mission, list_missions, record_mission, transition_mission_review_state, update_mission_status, update_mission_vault
from modules.charlie.outcome_closure import operational_outcome_closure, outcome_follow_up_mission
from modules.charlie.pr_reconciliation import mission_pr_reference, query_pr_state
from modules.charlie.review_readiness import cleared_review_packet, mission_dependency_ids
from modules.charlie.core_workflow import build_workflow_from_template, workflow_template
from modules.charlie.mission_governance import validate_acceptance_scope
from modules.charlie.evidence_reconciliation import targeted_workflow_return


def executive_mode():
    value = str(os.getenv("CHARLIE_EXECUTIVE_MODE", "observe") or "observe").strip().lower()
    return value if value in {"off", "observe", "active"} else "observe"


def run_executive_cycle(*, runner=None, database_url=None, connect_factory=None):
    if os.getenv("CHARLIE_CORE_EXECUTION_MODE") == INTAKE_EXECUTION_MODE:
        return {"success": False, "status": "scoped_intake_entry_required"}, 403
    mode = executive_mode()
    if mode == "off":
        return {"success": True, "status": "executive_disabled", "mode": mode}, 200
    loaded, loaded_status = _load_executive_missions(database_url=database_url, connect_factory=connect_factory)
    context, context_status = load_executive_context(database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400 or context_status >= 400:
        return {"success": False, "status": "executive_context_unavailable", "mode": mode, "mission_status": loaded_status, "policy_status": context_status}, 503
    manager_intake = consume_manager_dependencies(mode=mode, policies=context.get("policies", []),
        database_url=database_url, connect_factory=connect_factory)
    cycle = build_executive_cycle(loaded.get("missions", []), context.get("policies", []), runner=runner, goals=context.get("goals", []), trust=context.get("trust", []))
    results = []
    for command in cycle["commands"]:
        recorded, record_status = record_control_command(command, database_url=database_url, connect_factory=connect_factory)
        if record_status >= 400:
            results.append({"command": command, "status": "record_failed"})
            continue
        if not recorded.get("created"):
            outcome = _command_outcome(command, database_url, connect_factory)
            if outcome.get("satisfied"):
                results.append({"command": command, "status": "duplicate_outcome_confirmed", "outcome": outcome})
                continue
            if mode != "active" or not recorded.get("existing"):
                results.append({"command": command, "status": "duplicate_observed", "outcome": outcome})
                continue
        if mode != "active":
            complete_control_command(recorded["command_id"], success=True, result={"status": "observed_no_execution"}, database_url=database_url, connect_factory=connect_factory)
            results.append({"command": command, "status": "observed"})
            continue
        results.append(_execute_command(command, recorded["command_id"], database_url, connect_factory))
    if mode == "active":
        for escalation in cycle["escalations"]:
            generation = str(escalation.get("notification_fingerprint") or "initial")
            queued, queued_status = queue_outbox("NEEDS_OWNER_APPROVAL", escalation, idempotency_key=f"owner:{escalation.get('mission_id')}:{escalation.get('block_class')}:{generation}", database_url=database_url, connect_factory=connect_factory)
            if queued_status < 400 and str(escalation.get("action") or "").startswith("operational_outcome_"):
                mission = next((item for item in loaded.get("missions", []) if item.get("mission_id") == escalation.get("mission_id")), {})
                metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
                unfinished = dict(metadata.get("unfinished_business") or {})
                unfinished.update({
                    "notification_status": "queued",
                    "notification_outbox_id": queued.get("outbox_id"),
                    "notification_fingerprint": generation,
                })
                update_mission_vault(
                    escalation.get("mission_id"),
                    {"unfinished_business": unfinished},
                    notes="CHARLIE durably queued the unfinished-business executive notification.",
                    database_url=database_url,
                    connect_factory=connect_factory,
                )
    # The ordinary pickup caller records non-complete statuses even when the
    # legacy command list is empty. Preserve unrelated work and expose this
    # component failure through that existing heartbeat rail, without a send.
    intake_failed = manager_intake.get("failures", 0) > 0
    return {"success": not intake_failed,
            "status": "executive_cycle_component_failed" if intake_failed else "executive_cycle_complete",
            "mode": mode, "cycle": cycle, "results": results,
            "manager_dependency_intake": manager_intake}, 503 if intake_failed else 200


def _command_outcome(command, database_url, connect_factory):
    action = str(command.get("action") or "")
    mission_id = str(command.get("mission_id") or "")
    if action == "ensure_queue_progress" or not mission_id:
        return {"satisfied": True, "reason": "observation_command"}
    loaded, status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if status >= 400:
        return {"satisfied": False, "reason": "mission_reload_failed"}
    mission = loaded.get("mission") or {}
    current = str(mission.get("status") or "")
    targets = {
        "schedule_recovery": {"approved", "in_progress", "pr_ready", "release_approved", "merged", "deployed", "done"},
        "reconcile_pr": {"pr_ready", "release_approved", "merged", "deployed", "done", "blocked"},
        "decompose_acceptance": {"paused"},
        "create_incident_repair": {"paused"},
        "verify_and_delegate_review": {"release_approved", "merged", "deployed", "done"},
        "approve_next_work": {"approved", "in_progress", "pr_ready", "release_approved", "merged", "deployed", "done"},
        "reconcile_family": {"approved", "in_progress", "pr_ready", "release_approved", "merged", "deployed", "done"},
    }.get(action, set())
    if action == "repair_family_links":
        metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
        coordinator = metadata.get("mission_coordinator") if isinstance(metadata.get("mission_coordinator"), dict) else {}
        actual = sorted(str(value) for value in (coordinator.get("child_mission_ids") or []) if str(value))
        expected = sorted(str(value) for value in (command.get("child_mission_ids") or []) if str(value))
        return {
            "satisfied": bool(expected and actual == expected),
            "reason": "family_links_recorded" if expected and actual == expected else "family_links_missing",
            "mission_status": current,
        }
    if action == "record_outcome_follow_up":
        metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
        closure = metadata.get("outcome_closure") if isinstance(metadata.get("outcome_closure"), dict) else {}
        expected = str((command.get("outcome_closure") or {}).get("follow_up_mission_id") or "")
        return {
            "satisfied": bool(expected and closure.get("follow_up_mission_id") == expected),
            "reason": "outcome_follow_up_recorded" if expected and closure.get("follow_up_mission_id") == expected else "outcome_follow_up_missing",
            "mission_status": current,
        }
    return {"satisfied": current in targets, "reason": "desired_state_present" if current in targets else "desired_state_missing", "mission_status": current}


def _execute_command(command, command_id, database_url, connect_factory):
    action = command.get("action")
    if action == "schedule_recovery":
        return _execute_recovery(command, command_id, database_url, connect_factory)
    if action == "reconcile_pr":
        return _execute_pr_reconciliation(command, command_id, database_url, connect_factory)
    if action == "decompose_acceptance":
        return _execute_decomposition(command, command_id, database_url, connect_factory)
    if action == "create_incident_repair":
        return _execute_incident_repair(command, command_id, database_url, connect_factory)
    if action == "verify_and_delegate_review":
        return _execute_delegated_review(command, command_id, database_url, connect_factory)
    if action == "approve_next_work":
        return _execute_queue_selection(command, command_id, database_url, connect_factory)
    if action == "reconcile_family":
        return _execute_family_reconciliation(command, command_id, database_url, connect_factory)
    if action == "repair_family_links":
        return _execute_family_link_repair(command, command_id, database_url, connect_factory)
    if action == "record_outcome_follow_up":
        return _execute_outcome_follow_up(command, command_id, database_url, connect_factory)
    complete_control_command(command_id, success=True, result={"status": "runner_will_pick_approved_queue"}, database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "queue_progress_observed"}


def _execute_recovery(command, command_id, database_url, connect_factory):
    mission_id = command.get("mission_id")
    case, case_status = upsert_recovery_case(mission_id, command, database_url=database_url, connect_factory=connect_factory)
    if case_status >= 400:
        if case.get("status") == "recovery_limit_halted":
            loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
            mission = loaded.get("mission") if loaded_status < 400 and isinstance(loaded.get("mission"), dict) else {}
            metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
            packet = dict(metadata.get("review_packet") or {})
            packet.update({
                "review_status": "system_incident_halted",
                "blocked_agent": str(command.get("target_stage") or packet.get("blocked_agent") or "planner"),
                "blocked_reason": "Automatic recovery stopped at the durable mission recovery limit.",
                "recovery_limit": case,
                "recommended_next_action": "Repair the shared failure condition, then explicitly resume this mission.",
            })
            transition_mission_review_state(
                mission_id, "blocked", packet, expected_status="blocked",
                owner_decision="CORE halted repeated automatic recovery.",
                notes="Durable recovery circuit breaker reached its attempt limit.",
                database_url=database_url, connect_factory=connect_factory,
            )
        complete_control_command(command_id, success=False, result=case, error="recovery_budget_exhausted_or_unavailable", database_url=database_url, connect_factory=connect_factory)
        return {"command": command, "status": "system_incident_halted" if case.get("status") == "recovery_limit_halted" else "recovery_state_unavailable", "recovery": case}
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        complete_control_command(command_id, success=False, result=loaded, error="mission_reload_failed", database_url=database_url, connect_factory=connect_factory)
        return {"command": command, "status": "mission_reload_failed", "result": loaded, "recovery": case}
    mission = loaded.get("mission") if isinstance(loaded.get("mission"), dict) else {}
    if int(case.get("attempt_count") or 0) >= int(case.get("attempt_limit") or 3):
        return _execute_alternate_recovery(command, command_id, mission, case, database_url, connect_factory)
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    current_packet = metadata.get("review_packet") if isinstance(metadata.get("review_packet"), dict) else {}
    packet = cleared_review_packet(current_packet, reason="CHARLIE scheduled deterministic internal recovery", return_to_stage=command.get("target_stage") or "planner")
    packet["executive_recovery"] = {"recovery_id": case.get("recovery_id"), "fingerprint": command.get("fingerprint"), "authority_tier": command.get("authority_tier"), "policy_id": command.get("policy_id")}
    result, status = transition_mission_review_state(
        mission_id, "approved", packet,
        notes="CHARLIE executive control plane scheduled a recoverable internal block.",
        expected_status="blocked", database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    complete_control_command(command_id, success=success, result=result, error="" if success else result.get("status", "transition_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "recovery_queued" if success else "transition_failed", "result": result, "recovery": case}


def _execute_alternate_recovery(command, command_id, mission, case, database_url, connect_factory):
    """Change the repair strategy after repeated identical attempts; never spin or silently stop."""
    decision = adjudicate_block(mission)
    block_class = str(command.get("block_class") or decision.get("block_class") or "").strip()
    if block_class in {"system_repair_required", "environment_retry_required", "branch_repair_required"}:
        result = {
            "success": False,
            "status": "system_incident_halted",
            "mission_id": mission.get("mission_id") or command.get("mission_id"),
            "block_class": block_class,
            "fingerprint": command.get("fingerprint"),
            "attempt_count": case.get("attempt_count"),
            "attempt_limit": case.get("attempt_limit"),
            "next_action": "Repair or change the shared system condition before explicitly resuming this mission.",
        }
        complete_control_command(
            command_id,
            success=True,
            result=result,
            database_url=database_url,
            connect_factory=connect_factory,
        )
        return {"command": command, "status": "system_incident_halted", "result": result, "recovery": case}
    pending = decision.get("pending_rows") if isinstance(decision.get("pending_rows"), list) else []
    if decision.get("action") == "decompose_acceptance" or len(pending) >= 3:
        alternate = {**command, **decision, "action": "decompose_acceptance"}
        return _execute_decomposition(alternate, command_id, database_url, connect_factory)

    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    current_packet = metadata.get("review_packet") if isinstance(metadata.get("review_packet"), dict) else {}
    original_stage = str(command.get("target_stage") or current_packet.get("return_to_stage") or "builder")
    target_stage = "planner" if original_stage in {"builder", "tester", "qa_red_team", "reviewer"} else "architect"
    packet = cleared_review_packet(
        current_packet,
        reason="CHARLIE changed recovery strategy after the identical repair budget was exhausted.",
        return_to_stage=target_stage,
    )
    packet["executive_recovery"] = {
        "recovery_id": case.get("recovery_id"),
        "fingerprint": command.get("fingerprint"),
        "strategy": "alternate_planning",
        "prior_target_stage": original_stage,
        "authority_tier": command.get("authority_tier"),
        "policy_id": command.get("policy_id"),
    }
    result, status = transition_mission_review_state(
        mission.get("mission_id") or command.get("mission_id"), "approved", packet,
        notes="CHARLIE exhausted an identical repair strategy and routed the mission through fresh planning.",
        expected_status="blocked", database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    complete_control_command(
        command_id, success=success, result=result,
        error="" if success else result.get("status", "alternate_recovery_transition_failed"),
        database_url=database_url, connect_factory=connect_factory,
    )
    return {
        "command": command,
        "status": "alternate_recovery_queued" if success else "transition_failed",
        "result": result,
        "recovery": case,
        "target_stage": target_stage,
    }


def _execute_pr_reconciliation(command, command_id, database_url, connect_factory):
    mission_id = command.get("mission_id")
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        return _finish_failure(command, command_id, loaded, "mission_reload_failed", database_url, connect_factory)
    mission = loaded.get("mission") or {}
    pr_state = query_pr_state(mission_pr_reference(mission))
    dependency_states, dependency_error = _load_dependency_states(
        mission, database_url=database_url, connect_factory=connect_factory,
    )
    if dependency_error:
        return _finish_failure(
            command, command_id, dependency_error, "dependency_state_reload_failed",
            database_url, connect_factory,
        )
    decision = adjudicate_block(
        mission, pr_state=pr_state, dependency_states=dependency_states,
    )
    if decision.get("action") == "recover_stage":
        recovery = {**command, **decision, "action": "schedule_recovery"}
        return _execute_recovery(recovery, command_id, database_url, connect_factory)
    if decision.get("action") not in {"reconcile_pr_ready", "reconcile_merged"}:
        return _finish_failure(command, command_id, decision, "pr_not_reconcilable", database_url, connect_factory)
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    packet = dict(metadata.get("review_packet") or {})
    pr_decision = decision.get("pr_decision") or {}
    target_status = "merged" if decision["action"] == "reconcile_merged" else "pr_ready"
    packet.update({
        "review_status": "ready_for_owner_review" if target_status == "pr_ready" else "merged",
        "blocked_agent": "", "blocked_reason": "", "unresolved_blockers": [],
        "recommended_owner_decision": "approve_final_release" if target_status == "pr_ready" else "",
        "recommended_next_action": "Review the current green PR." if target_status == "pr_ready" else "PR is merged.",
        "tested_revision": pr_decision.get("head_sha") or pr_state.get("headRefOid"),
        "github_reconciliation": {"status": "authoritative", "head_sha": pr_state.get("headRefOid"), "decision": pr_decision.get("reason")},
        "block_adjudication": decision,
    })
    result, status = transition_mission_review_state(
        mission_id, target_status, packet, expected_status="blocked",
        notes="CHARLIE reconciled stale blocked state against authoritative GitHub evidence.",
        database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    complete_control_command(command_id, success=success, result=result, error="" if success else result.get("status", "transition_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "pr_reconciled" if success else "transition_failed", "result": result}


def _execute_decomposition(command, command_id, database_url, connect_factory):
    mission_id = command.get("mission_id")
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        return _finish_failure(command, command_id, loaded, "mission_reload_failed", database_url, connect_factory)
    mission = loaded.get("mission") or {}
    decision = adjudicate_block(mission)
    if decision.get("action") != "decompose_acceptance":
        return _finish_failure(command, command_id, decision, "decomposition_no_longer_applicable", database_url, connect_factory)
    rows = decision.get("pending_rows") or []
    groups = [rows[index:index + 2] for index in range(0, min(len(rows), 8), 2)]
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    vault = mission.get("vault") if isinstance(mission.get("vault"), dict) else {}
    allowed_files = metadata.get("allowed_files") or vault.get("allowed_files") or vault.get("scope_files") or []
    child_ids = []
    child_results = []
    for index, group in enumerate(groups, start=1):
        scope_validation = validate_acceptance_scope(group, allowed_files)
        if not scope_validation["satisfiable"]:
            return _finish_failure(
                command, command_id,
                {"scope_validation": scope_validation, "slice": index},
                "child_acceptance_scope_unsatisfiable",
                database_url, connect_factory,
            )
        child_id = _child_id(mission_id, group)
        child_ids.append(child_id)
        criteria = [str(row.get("requirement") or row.get("criterion") or row.get("summary") or row.get("id") or "").strip() for row in group]
        recovery_template = workflow_template("software_build")
        recovery_template["agent_order"] = ["source_mapper", "builder", "tester", "evidence_reviewer", "reviewer"]
        child = {
            "mission_id": child_id, "status": "approved",
            "title": f"{mission.get('title') or mission_id} - recovery slice {index}",
            "raw_text": "Complete only this bounded recovery slice:\n- " + "\n- ".join(criteria),
            "urgency": mission.get("urgency") or "P1", "mission_type": mission.get("mission_type") or "system improvement",
            "approval_level": mission.get("approval_level") or "LEVEL 3",
            "metadata": {
                "mission_family": {"parent_mission_id": mission_id, "relationship": "acceptance_recovery"},
                "acceptance_criteria": criteria,
                "mission_governance": {"acceptance_matrix": group, "frozen": True},
                "agent_workflow": build_workflow_from_template(recovery_template),
                "charlie_core": {
                    "workflow_template": {**recovery_template, "pipeline_profile": "bounded_recovery_slice", "right_sized": True},
                    "project_truth": {"workflow_template": "software_build", "pipeline_profile": "bounded_recovery_slice"},
                },
                "allowed_files": allowed_files,
                "charlie_adjudication": {
                    "parent_fingerprint": decision.get("fingerprint"), "slice": index,
                    "scope_validation": scope_validation,
                },
            },
        }
        stored, stored_status = record_mission(child, {"source": "charlie_executive_adjudication", "message_id": child_id}, database_url=database_url, connect_factory=connect_factory)
        child_results.append({"mission_id": child_id, "status_code": stored_status, "result": stored})
        if stored_status >= 400:
            return _finish_failure(command, command_id, {"children": child_results}, "child_creation_failed", database_url, connect_factory)
    packet = dict(metadata.get("review_packet") or {})
    packet.update({
        "review_status": "decomposed_recovery_waiting", "blocked_agent": "", "blocked_reason": "",
        "unresolved_blockers": [], "recommended_owner_decision": "",
        "recommended_next_action": f"CHARLIE created {len(child_ids)} bounded recovery missions. No owner action is required.",
        "block_adjudication": {**decision, "child_mission_ids": child_ids},
    })
    result, status = transition_mission_review_state(
        mission_id, "paused", packet, expected_status="blocked",
        owner_decision="CHARLIE decomposed the oversized recovery; parent waits for bounded child results.",
        notes="CHARLIE decomposed an exhausted oversized failure without escalating false owner work.",
        database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    complete_control_command(command_id, success=success, result={"parent": result, "children": child_results}, error="" if success else result.get("status", "transition_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "decomposed" if success else "transition_failed", "result": result, "child_mission_ids": child_ids}


def _execute_incident_repair(command, command_id, database_url, connect_factory):
    """Turn a circuit-breaker halt into one canonical bounded repair, never owner noise."""
    mission_id = str(command.get("mission_id") or "")
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        return _finish_failure(command, command_id, loaded, "mission_reload_failed", database_url, connect_factory)
    mission = loaded.get("mission") or {}
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    packet = dict(metadata.get("review_packet") or {})
    if str(packet.get("review_status") or "") != "system_incident_halted":
        return _finish_failure(command, command_id, packet, "incident_no_longer_halted", database_url, connect_factory)
    fingerprint = str(command.get("fingerprint") or stable_incident_fingerprint(mission))
    child_id = f"{mission_id}-RI{hashlib.sha256((mission_id + ':' + fingerprint).encode('utf-8')).hexdigest()[:8].upper()}"
    blockers = packet.get("active_blockers") if isinstance(packet.get("active_blockers"), list) else []
    blocker_lines = [str(item.get("reason") or "").strip() for item in blockers if isinstance(item, dict) and str(item.get("reason") or "").strip()]
    criteria = [
        "Inspect and consolidate the halted mission's current Security, Evidence Reviewer and Reviewer artifacts into one root-cause statement.",
        "Resolve every pre-builder evidence and policy gate before enabling Builder; never send a no-change candidate through release review.",
        "Produce one candidate-bound implementation and deterministic positive, negative, authority and no-mutation tests.",
        "Keep customer communication, public publishing, money, stock promises, livestock records, credentials, destructive operations and migrations outside this repair.",
        "Run a non-mutating live smoke check and return exact operational evidence to the parent mission.",
    ]
    template = workflow_template("software_build")
    child = {
        "mission_id": child_id,
        "status": "approved",
        "title": f"Incident repair: {mission.get('title') or mission_id}",
        "raw_text": "Repair the shared failure that caused the parent circuit breaker to halt.\n\nObserved blockers:\n- " + ("\n- ".join(blocker_lines) or str(packet.get("blocked_reason") or "review evidence was not releasable")) + "\n\nAcceptance criteria:\n- " + "\n- ".join(criteria),
        "urgency": mission.get("urgency") or "P1",
        "mission_type": "system improvement",
        "approval_level": "LEVEL 3",
        "owner_decision": "CHARLIE authorised a bounded internal incident repair; no protected business action is authorised.",
        "metadata": {
            "mission_family": {
                "root_mission_id": ((metadata.get("mission_family") or {}).get("root_mission_id") if isinstance(metadata.get("mission_family"), dict) else "") or mission_id,
                "parent_mission_id": mission_id,
                "relationship": "system_incident_repair",
            },
            "acceptance_criteria": criteria,
            "agent_workflow": build_workflow_from_template(template),
            "charlie_core": {"workflow_template": template, "project_truth": {"workflow_template": "software_build"}},
            "protected_operations": [],
            "explicit_exclusions": ["production writes", "livestock mutations", "customer sends", "money movement", "public publishing", "migrations"],
            "incident_repair": {"parent_fingerprint": fingerprint, "source_blockers": blockers, "canonical": True},
        },
    }
    stored, stored_status = record_mission(
        child, {"source": "charlie_system_incident_repair", "message_id": child_id},
        database_url=database_url, connect_factory=connect_factory,
    )
    if stored_status >= 400:
        return _finish_failure(command, command_id, stored, "incident_child_creation_failed", database_url, connect_factory)
    preserved_incident = {
        "blocked_reason": packet.get("blocked_reason"),
        "active_blockers": blockers,
        "fingerprint": fingerprint,
    }
    packet.update({
        "review_status": "incident_repair_waiting",
        "blocked_agent": "",
        "blocked_reason": "",
        "active_blockers": [],
        "recommended_owner_decision": "",
        "recommended_next_action": f"CHARLIE created canonical repair {child_id}; no owner action is required.",
        "system_incident_evidence": preserved_incident,
    })
    coordinator = dict(metadata.get("mission_coordinator") or {})
    coordinator.update({"status": "waiting_children", "child_mission_ids": [child_id], "canonical_repair_id": child_id})
    vault_result, vault_status = update_mission_vault(
        mission_id, {"mission_coordinator": coordinator},
        notes="CHARLIE recorded the canonical system-incident repair child.",
        database_url=database_url, connect_factory=connect_factory,
    )
    if vault_status >= 400:
        return _finish_failure(command, command_id, vault_result, "incident_parent_link_failed", database_url, connect_factory)
    result, status = transition_mission_review_state(
        mission_id, "paused", packet, expected_status="blocked",
        owner_decision="CHARLIE contained the incident and started one bounded internal repair.",
        notes="CHARLIE converted a circuit-breaker halt into one canonical repair mission.",
        database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    payload = {"parent": result, "child": stored, "child_mission_id": child_id}
    complete_control_command(command_id, success=success, result=payload, error="" if success else result.get("status", "incident_transition_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "incident_repair_created" if success else "incident_transition_failed", "result": payload}


def stable_incident_fingerprint(mission):
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    packet = metadata.get("review_packet") if isinstance(metadata.get("review_packet"), dict) else {}
    raw = "|".join([
        str(mission.get("mission_id") or ""),
        str(packet.get("blocked_agent") or ""),
        str(packet.get("blocked_reason") or ""),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _child_id(parent_id, rows):
    raw = parent_id + ":" + ":".join(str(row.get("id") or row.get("requirement") or "") for row in rows)
    return f"{parent_id}-R{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:8].upper()}"


def _finish_failure(command, command_id, result, error, database_url, connect_factory):
    complete_control_command(command_id, success=False, result=result, error=error, database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": error, "result": result}


def _load_executive_missions(*, database_url=None, connect_factory=None):
    """Load every actionable queue independently so old terminal rows cannot hide work."""
    statuses = ("in_progress", "blocked", "pr_ready", "release_approved", "approved", "new", "paused", "merged", "deployed", "done")
    missions = []
    seen = set()
    terminal_statuses = {"merged", "deployed", "done"}
    for status in statuses:
        result, status_code = list_missions(
            status=status,
            limit=100,
            compact=status in terminal_statuses,
            outcome_candidates=status in terminal_statuses,
            exclude_execution_held=True,
            database_url=database_url,
            connect_factory=connect_factory,
        )
        if status_code >= 400:
            return {"success": False, "status": "executive_mission_bucket_unavailable", "failed_bucket": status, "missions": []}, status_code
        for mission in result.get("missions", []):
            mission_id = mission.get("mission_id")
            if mission_id and mission_id not in seen:
                seen.add(mission_id)
                missions.append(mission)
    return {"success": True, "status": "ok", "missions": missions}, 200


def _execute_family_link_repair(command, command_id, database_url, connect_factory):
    mission_id = str(command.get("mission_id") or "")
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        return _finish_failure(command, command_id, loaded, "mission_reload_failed", database_url, connect_factory)
    mission = loaded.get("mission") or {}
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    coordinator = dict(metadata.get("mission_coordinator") or {})
    child_ids = sorted({str(value) for value in (command.get("child_mission_ids") or []) if str(value)})
    coordinator.update({"status": "waiting_children", "child_mission_ids": child_ids})
    result, status = update_mission_vault(
        mission_id, {"mission_coordinator": coordinator},
        notes="CHARLIE reconciled the parent coordinator from authoritative child mission links.",
        database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    complete_control_command(command_id, success=success, result=result, error="" if success else result.get("status", "family_link_repair_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "family_links_repaired" if success else "family_link_repair_failed", "result": result}


def _execute_outcome_follow_up(command, command_id, database_url, connect_factory):
    mission_id = str(command.get("mission_id") or "")
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        return _finish_failure(command, command_id, loaded, "mission_reload_failed", database_url, connect_factory)
    mission = loaded.get("mission") or {}
    closure = operational_outcome_closure(mission)
    if not closure.get("unfinished"):
        complete_control_command(command_id, success=True, result={"status": "operational_outcome_complete"}, database_url=database_url, connect_factory=connect_factory)
        return {"command": command, "status": "operational_outcome_complete"}
    child = outcome_follow_up_mission(mission, closure)
    stored, stored_status = record_mission(
        child, {"source": "charlie_operational_outcome", "message_id": child.get("mission_id")},
        database_url=database_url, connect_factory=connect_factory,
    )
    if stored_status >= 400:
        return _finish_failure(command, command_id, stored, "outcome_follow_up_creation_failed", database_url, connect_factory)
    result, status = update_mission_vault(
        mission_id,
        {"outcome_closure": closure, "unfinished_business": {**closure, "status": "follow_up_proposed"}},
        notes="CHARLIE recorded unfinished business and proposed the linked operational outcome mission.",
        database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    payload = {"parent": result, "follow_up": stored, "follow_up_mission_id": child.get("mission_id"), "outcome_closure": closure}
    complete_control_command(command_id, success=success, result=payload, error="" if success else result.get("status", "outcome_closure_write_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "outcome_follow_up_proposed" if success else "outcome_closure_write_failed", "result": payload}


def _execute_family_reconciliation(command, command_id, database_url, connect_factory):
    mission_id = command.get("mission_id")
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        return _finish_failure(command, command_id, loaded, "mission_reload_failed", database_url, connect_factory)
    child_states = command.get("child_states") if isinstance(command.get("child_states"), dict) else {}
    current_states = {}
    for child_id in child_states:
        child, child_status = get_mission(child_id, database_url=database_url, connect_factory=connect_factory)
        if child_status >= 400:
            return _finish_failure(command, command_id, child, "family_child_reload_failed", database_url, connect_factory)
        current_states[child_id] = str((child.get("mission") or {}).get("status") or "").lower()
    terminal = {"done", "merged", "deployed", "rejected", "cancelled"}
    if not current_states or any(status not in terminal for status in current_states.values()):
        return _finish_failure(command, command_id, {"child_states": current_states}, "family_children_incomplete", database_url, connect_factory)
    mission = loaded.get("mission") or {}
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    packet = cleared_review_packet(
        metadata.get("review_packet") or {},
        reason="all bounded child repairs reached terminal state and their evidence must be reconciled",
        return_to_stage="evidence_reviewer",
    )
    packet["mission_family_reconciliation"] = {
        "version": "charlie_family_reconciliation_v1",
        "child_states": current_states,
        "closure_owner": "CHARLIE",
    }
    workflow = [
        dict(item)
        for item in (mission.get("agent_workflow") if isinstance(mission.get("agent_workflow"), list) else [])
        if isinstance(item, dict)
    ]
    sequence = [
        str(item.get("agent") or "").strip().lower()
        for item in workflow
    ]
    if "evidence_reviewer" not in sequence:
        return _finish_failure(
            command,
            command_id,
            {"workflow_agents": sequence},
            "family_reconciliation_stage_missing",
            database_url,
            connect_factory,
        )
    target_index = sequence.index("evidence_reviewer")
    preserved_agents = [
        sequence[index]
        for index in range(target_index)
        if str((workflow[index] or {}).get("status") or "").strip().lower() == "complete"
        and (workflow[index] or {}).get("completed_at")
    ]
    coordinator_only = not preserved_agents
    if coordinator_only:
        by_agent = {
            str(item.get("agent") or "").strip().lower(): dict(item)
            for item in workflow
        }
        resumed_workflow = []
        for agent, stage_status in (
            ("evidence_reviewer", "active"),
            ("reviewer", "pending"),
            ("publisher", "pending"),
        ):
            item = by_agent.get(agent) or {
                "agent": agent,
                "purpose": "Reconcile and close terminal child evidence.",
                "findings": "",
                "handoff_to": "",
            }
            item.update({"status": stage_status, "completed_at": None})
            resumed_workflow.append(item)
    else:
        resumed_workflow = targeted_workflow_return(
            workflow,
            "evidence_reviewer",
            "Reconcile terminal child delivery and operational evidence.",
            preserve_agents=preserved_agents,
        )
    coordinator = dict(metadata.get("mission_coordinator") or {})
    coordinator.update(
        {
            "status": "reconciling_children",
            "child_mission_ids": list(current_states),
            "completed_child_ids": list(current_states),
            "child_states": current_states,
        }
    )
    result, status = update_mission_vault(
        mission_id,
        {
            "review_packet": packet,
            "agent_workflow": resumed_workflow,
            "mission_coordinator": coordinator,
            "execution_lease": {},
            "targeted_invalidation": {
                "version": "charlie_targeted_invalidation_v1",
                "target_agent": "evidence_reviewer",
                "preserved_agents": preserved_agents,
                "reason": "terminal_child_evidence_reconciliation",
                "coordinator_reconciliation": coordinator_only,
            },
        },
        status="approved",
        expected_status="paused",
        owner_decision=(
            "CHARLIE resumed only Evidence Review after every bounded child reached a terminal state; "
            "completed upstream work remains preserved."
        ),
        notes="CHARLIE atomically resumed the decomposed parent at Evidence Reviewer.",
        database_url=database_url,
        connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    complete_control_command(command_id, success=success, result=result, error="" if success else result.get("status", "transition_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "family_reconciled" if success else "transition_failed", "result": result}


def _execute_delegated_review(command, command_id, database_url, connect_factory):
    mission_id = command.get("mission_id")
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        return _finish_failure(command, command_id, loaded, "mission_reload_failed", database_url, connect_factory)
    mission = loaded.get("mission") or {}
    preliminary = delegated_review_assessment(mission)
    if not preliminary.get("allowed"):
        return _finish_failure(command, command_id, preliminary, "delegated_review_denied", database_url, connect_factory)
    pr_state = query_pr_state(preliminary.get("pr_reference"))
    dependency_states, dependency_error = _load_dependency_states(
        mission, database_url=database_url, connect_factory=connect_factory,
    )
    if dependency_error:
        return _finish_failure(
            command, command_id, dependency_error, "dependency_state_reload_failed",
            database_url, connect_factory,
        )
    assessment = delegated_review_assessment(
        mission, pr_state=pr_state, dependency_states=dependency_states,
    )
    if not assessment.get("allowed") or assessment.get("action") != "delegate_final_review":
        return _finish_failure(command, command_id, assessment, "delegated_review_verification_failed", database_url, connect_factory)
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    packet = dict(metadata.get("review_packet") or {})
    packet.update({
        "review_status": "charlie_delegated_final_approved",
        "recommended_next_action": "CORE release bridge will merge, deploy, and verify the approved low-risk change.",
        "delegated_review": {
            "version": "charlie_delegated_review_v1", "decision": "approve_final_release",
            "authority_tier": command.get("authority_tier"), "policy_id": command.get("policy_id"),
            "reason": assessment.get("reason"), "pr_head_sha": (assessment.get("reconciliation") or {}).get("head_sha"),
        },
    })
    result, status = transition_mission_review_state(
        mission_id, "release_approved", packet, expected_status="pr_ready",
        owner_decision="CHARLIE approved final release under bounded delegated review policy.",
        notes="CHARLIE delegated review passed current PR, evidence, acceptance, and protected-surface gates.",
        database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    complete_control_command(command_id, success=success, result={"assessment": assessment, "transition": result}, error="" if success else result.get("status", "transition_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "delegated_review_approved" if success else "transition_failed", "result": result}


def _load_dependency_states(mission, *, database_url=None, connect_factory=None):
    states = {}
    for dependency_id in mission_dependency_ids(mission):
        loaded, status = get_mission(
            dependency_id, database_url=database_url, connect_factory=connect_factory,
        )
        if status >= 400:
            return {}, {
                "status": "dependency_state_unavailable",
                "dependency_id": dependency_id,
                "status_code": status,
            }
        dependency = loaded.get("mission") if isinstance(loaded.get("mission"), dict) else {}
        states[dependency_id] = str(dependency.get("status") or "unknown").lower()
    return states, None


def _execute_queue_selection(command, command_id, database_url, connect_factory):
    mission_id = command.get("mission_id")
    loaded, loaded_status = get_mission(mission_id, database_url=database_url, connect_factory=connect_factory)
    if loaded_status >= 400:
        return _finish_failure(command, command_id, loaded, "mission_reload_failed", database_url, connect_factory)
    mission = loaded.get("mission") or {}
    assessment = queue_candidate_assessment(mission)
    if not assessment.get("allowed"):
        return _finish_failure(command, command_id, assessment, "queue_selection_denied", database_url, connect_factory)
    result, status = update_mission_status(
        mission_id, "approved", expected_status="new",
        owner_decision="CHARLIE selected this low-risk mission as the next goal-aligned work item.",
        notes="CHARLIE maintained the bounded three-mission execution runway.",
        metadata={"charlie_queue_selection": {"policy_id": command.get("policy_id"), "priority_score": command.get("priority_score")}},
        database_url=database_url, connect_factory=connect_factory,
    )
    success = status < 400 and result.get("success")
    complete_control_command(command_id, success=success, result=result, error="" if success else result.get("status", "transition_failed"), database_url=database_url, connect_factory=connect_factory)
    return {"command": command, "status": "queue_selected" if success else "transition_failed", "result": result}


def run_manager_dependency_intake_cycle(*, policy_id, scope_sha256, database_url=None, connect_factory=None):
    """Receipt-only entry. Caller must establish the signed provider/controller gate."""
    if not re.fullmatch(r"[a-f0-9]{64}", str(scope_sha256 or "")):
        return {"success": False, "status": "intake_scope_binding_invalid"}, 400
    context, status = load_manager_dependency_policy(policy_id, database_url=database_url,
        connect_factory=connect_factory)
    if status >= 400:
        return context, status
    policy = context["policies"][0]
    digest = hashlib.sha256(json.dumps(policy.get("scope"), sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()
    if policy.get("policy_id") != policy_id or digest != scope_sha256:
        return {"success": False, "status": "intake_policy_scope_changed"}, 409
    result = consume_manager_dependencies(mode="active", policies=[policy],
        database_url=database_url, connect_factory=connect_factory)
    success = result.get("failures") == 0 and result.get("status") == "manager_dependency_intake_checked"
    return {"success": success, "status": "scoped_intake_cycle_complete" if success else "scoped_intake_cycle_failed",
        "manager_dependency_intake": result, "mission_pickup_attempted": False,
        "release_attempted": False}, 200 if success else 503


# This is the hosted executive plane, never a local CORE/watchdog starter.
_CEO_START_LOCK = Lock()
_CEO_STARTED_PID = None
_CEO_POLL_SECONDS = 60
_CEO_HEARTBEAT_SECONDS = 20
_CEO_COUNT_KEYS = ("processed_count", "deferred_count", "failed_count",
                   "blocked_count", "notification_queued_count")


def _ceo_host_identity(environ=None, *, process_nonce=None):
    source = os.environ if environ is None else environ
    if source.get("CHARLIE_CEO_WORKER_ENABLED") != "1" or source.get("RENDER") != "true":
        return None
    service = str(source.get("RENDER_SERVICE_ID") or "")
    revision = str(source.get("RENDER_GIT_COMMIT") or "")
    instance = str(source.get("RENDER_INSTANCE_ID") or "")
    if (not re.fullmatch(r"srv-[a-z0-9]+", service)
            or not re.fullmatch(r"[a-f0-9]{40}", revision)
            or not instance.startswith(service + "-")
            or not re.fullmatch(r"srv-[a-z0-9-]{5,196}", instance)):
        return None
    from modules.charlie.private_policy import private_policy
    from modules.charlie.private_store import stable_id
    policy = private_policy(source)
    if not policy.get("enabled"):
        return None
    return {
        "binding_id": stable_id("OWNER", policy["owner_user_id"], policy["owner_chat_id"]),
        "identity": {"service_id": service, "source_revision": revision,
                     "instance_id": instance, "process_nonce": str(process_nonce or uuid4())},
    }


class _CeoTickGuard:
    """Current DB fence before work; a heartbeat is not action authority."""

    def __init__(self, store, lease, deadline, *, db=None):
        self.store, self.lease, self.deadline = store, lease, deadline
        self.db = dict(db or {})
        self.lost = Event()
        self.lock = Lock()
        self.policy_contract = None

    def __call__(self):
        if self.lost.is_set() or monotonic() >= self.deadline:
            return False
        with self.lock:
            if self.lost.is_set() or monotonic() >= self.deadline:
                return False
            result, code = self.store.heartbeat_ceo_tick(self.lease, **self.db)
            if code >= 400 or result.get("success") is not True:
                self.lost.set()
                return False
            self.policy_contract = result.get("policy_contract")
            return True

    def remaining_seconds(self):
        return max(0.0, self.deadline - monotonic())


def run_hosted_ceo_tick(host, *, tick_store=None, work=None, db=None):
    """One fenced native cycle. No free-form executor, local runner or startup."""
    if (not isinstance(host, dict) or set(host) != {"binding_id", "identity"}
            or not isinstance(host.get("identity"), dict)):
        return {"success": False, "status": "ceo_host_identity_required"}, 400
    if tick_store is None:
        from modules.charlie import executive_store as tick_store
    db = dict(db or {})
    claim_started = monotonic()
    claimed, code = tick_store.claim_ceo_tick(host["binding_id"], host["identity"], **db)
    if code >= 400 or claimed.get("status") != "ceo_tick_claimed":
        return claimed, code
    lease = claimed["lease"]
    try:
        admitted = datetime.fromisoformat(claimed["claimed_at"])
        expires = datetime.fromisoformat(claimed["cycle_deadline_at"])
        if admitted.tzinfo is None or expires.tzinfo is None:
            raise ValueError("aware_clock_required")
        seconds = min(90.0, (expires - admitted).total_seconds())
        if seconds <= 0:
            raise ValueError("positive_window_required")
    except (KeyError, TypeError, ValueError):
        return {"success": False, "status": "ceo_claim_clock_invalid",
                "lease": lease, "reconciliation_required": True,
                "retry_permitted": False}, 503
    # Conservatively include claim transport and collection in the local hint.
    # DB-time predicates remain authoritative for every mutation.
    guard = _CeoTickGuard(tick_store, lease, claim_started + seconds, db=db)
    stop = Event()

    def heartbeat():
        while not stop.wait(_CEO_HEARTBEAT_SECONDS):
            try:
                if not guard():
                    return
            except Exception:
                guard.lost.set()
                return

    monitor = Thread(target=heartbeat, name="charlie-ceo-heartbeat", daemon=True)
    monitor.start()
    counts = dict.fromkeys(_CEO_COUNT_KEYS, 0)
    status, error, sweep_completed = "failed", "cycle_internal_failure", False
    native_stages = work is None
    uncertain = False
    stage_in_progress = False

    def add_counts(values):
        if not isinstance(values, dict):
            raise ValueError("typed_stage_counts_required")
        for key in _CEO_COUNT_KEYS:
            value = values.get(key, 0)
            if type(value) is not int or not 0 <= value <= 999999 or counts[key] + value > 999999:
                raise ValueError("bounded_stage_count_required")
            counts[key] += value

    try:
        if not guard():
            error = "cycle_deadline_exceeded" if guard.remaining_seconds() <= 0 else "lease_lost"
        else:
            capabilities = set(claimed["policy_contract"]["scope"].get("allowed_capabilities", []))
            # Canonical generation rotates first access to the unchanged 90s
            # window. Sustained delivery/Admin work cannot consume every CORE
            # dispatch window; no deadline/cap is lowered or widened.
            work_first = native_stages and "core_engineering_task" in capabilities and lease["generation"] % 2 == 0
            if native_stages:
                from modules.charlie.private_briefing import run_ceo_work
                work = run_ceo_work
                if not work_first and "private_ceo_notify" in capabilities:
                    stage_in_progress = True
                    delivery = _deliver_hosted_ceo_notifications(lease, guard=guard, db=db)
                    add_counts(delivery.get("worker_counts"))
                    uncertain = delivery.get("reconciliation_required") is True
                    stage_in_progress = False
                if not work_first and not uncertain and "github_pr_scope_read" in capabilities and guard():
                    stage_in_progress = True
                    admin = _run_hosted_ceo_admin(lease, claimed["policy_contract"], guard=guard, db=db)
                    add_counts(admin)
                    uncertain = admin.get("reconciliation_required") is True
                    stage_in_progress = False
            if not uncertain:
                stage_in_progress = True
                result = work(lease, claimed["policy_contract"], guard=guard,
                              sweep_due=bool(claimed.get("sweep_due")), db=db)
                if (not isinstance(result, dict) or type(result.get("success")) is not bool
                        or not isinstance(result.get("counts"), dict)):
                    raise ValueError("typed_cycle_result_required")
                add_counts(result["counts"])
                uncertain = result.get("reconciliation_required") is True
                if not uncertain:
                    stage_in_progress = False
                if work_first and not uncertain and "private_ceo_notify" in capabilities and guard() and guard.remaining_seconds() >= 25:
                    stage_in_progress = True
                    delivery = _deliver_hosted_ceo_notifications(lease, guard=guard, db=db)
                    add_counts(delivery.get("worker_counts"))
                    uncertain = delivery.get("reconciliation_required") is True
                    stage_in_progress = uncertain
                if work_first and not uncertain and "github_pr_scope_read" in capabilities and guard() and guard.remaining_seconds() >= 80:
                    stage_in_progress = True
                    admin = _run_hosted_ceo_admin(lease, claimed["policy_contract"], guard=guard, db=db)
                    add_counts(admin)
                    uncertain = admin.get("reconciliation_required") is True
                    stage_in_progress = uncertain
                if guard.lost.is_set():
                    error = "lease_lost"
                elif guard.remaining_seconds() <= 0:
                    error = "cycle_deadline_exceeded"
                else:
                    success = (result.get("success") is True and counts["failed_count"] == 0
                               and counts["blocked_count"] == 0)
                    status = "succeeded" if success else "partial"
                    error = "" if status == "succeeded" else "source_unavailable"
                    sweep_completed = status == "succeeded" and result.get("sweep_completed") is True
    except Exception:
        # Business text, credential/connection values and raw exceptions never
        # enter heartbeat telemetry. Canonical component records retain detail.
        status, error = "failed", "cycle_internal_failure"
        uncertain = uncertain or stage_in_progress
    finally:
        stop.set()
        # A current bounded DB check can spend 3s connecting plus 3s in SQL.
        # This remains inside the separate 30s cleanup margin.
        monitor.join(timeout=7)
    if monitor.is_alive():
        return {"success": False, "status": "ceo_heartbeat_cleanup_uncertain",
                "lease": lease, "reconciliation_required": True,
                "retry_permitted": False}, 503
    if uncertain:
        return {"success": False, "status": "ceo_component_reconciliation_required",
                "lease": lease, "reconciliation_required": True,
                "retry_permitted": False}, 503
    if guard.lost.is_set():
        # A refused/unknown heartbeat does not establish a safe finish. Observe
        # the canonical fence passively; never repeat that write or its effects.
        return {"success": False, "status": "ceo_guard_reconciliation_required",
                "lease": lease, "reconciliation_required": True,
                "retry_permitted": False}, 503
    outcome = {"status": status, "error_code": error, "counts": counts,
               "sweep_completed": sweep_completed}
    return tick_store.finish_ceo_tick(lease, outcome, **db)


def start_ceo_runtime(environ=None):
    """Default-disabled hosted driver; canonical DB claims own every cycle."""
    global _CEO_STARTED_PID
    host = _ceo_host_identity(environ, process_nonce=uuid4())
    if host is None:
        return False
    with _CEO_START_LOCK:
        pid = os.getpid()
        if _CEO_STARTED_PID == pid:
            return False
        from modules.charlie import executive_store as store

        def loop():
            wait = Event()
            pending = None
            pending_unknown = False
            while True:
                try:
                    if pending_unknown:
                        observed, code = store.read_ceo_worker_status(host["binding_id"])
                        if code < 400 and _ceo_passive_reconciled(host, observed):
                            pending_unknown = False
                    elif pending is not None:
                        observed, code = store.read_ceo_worker_status(
                            host["binding_id"], lease=pending)
                        if code < 400 and observed.get("reconciliation") in {
                                "expired", "finished", "interrupted", "not_owned_or_superseded"}:
                            pending = None
                        # Reconciliation never repeats the uncertain write or
                        # its work. A later fresh cycle has a separate fence.
                    else:
                        result, _code = run_hosted_ceo_tick(host, tick_store=store)
                        if result.get("reconciliation_required"):
                            pending = result.get("lease")
                            if not isinstance(pending, dict):
                                pending = None
                                pending_unknown = True
                                logging.getLogger(__name__).error(
                                    "CHARLIE CEO driver held: uncertain lease identity unavailable")
                except Exception:
                    # Do not log raw database/model/provider values or blindly
                    # rerun an operation whose result has become unknown.
                    logging.getLogger(__name__).error(
                        "CHARLIE CEO driver held: reconciling canonical status without replay")
                    pending, pending_unknown = None, True
                wait.wait(_CEO_POLL_SECONDS)

        _CEO_STARTED_PID = pid
        try:
            Thread(target=loop, name="charlie-ceo-runtime", daemon=True).start()
        except Exception:
            _CEO_STARTED_PID = None
            return False
    return True


def _ceo_passive_reconciled(host, observed):
    """An unknown driver outcome permits only passive status until unowned.

    This never declares a task/model/send successful. Their canonical once and
    uncertainty records remain authoritative during any subsequent fresh tick.
    """
    if (not isinstance(observed, dict) or observed.get("success") is not True
            or observed.get("status") != "ceo_worker_status"
            or observed.get("current_policy_status") != "current"):
        return False
    row = observed.get("worker")
    if (not isinstance(row, dict) or row.get("binding_id") != host["binding_id"]
            or row.get("expected_service_id") != host["identity"]["service_id"]
            or row.get("expected_source_revision") != host["identity"]["source_revision"]):
        return False
    if row.get("lease_id") is None:
        return row.get("lease_until") is None
    try:
        now = datetime.fromisoformat(observed["db_observed_at"])
        until = datetime.fromisoformat(str(row["lease_until"]))
        return now.tzinfo is not None and until.tzinfo is not None and until <= now
    except (KeyError, TypeError, ValueError):
        return False


def _run_hosted_ceo_admin(lease=None, policy_contract=None, *, guard=None, db=None):
    """At most one scoped open Admin read, or one canonical interrupted HOLD.

    The selector is a short guarded RW transaction (the guard locks its current
    state); it performs no writes itself. It commits before the existing typed
    claim/delegate/result operation. It never retries waiting_external work.
    """
    import math
    counts = {key: 0 for key in ("processed_count", "deferred_count", "failed_count",
                                "blocked_count", "notification_queued_count")}
    if (lease is None or not isinstance(policy_contract, dict) or not callable(guard)
            or not callable(getattr(guard, "remaining_seconds", None))
            or (db is not None and (not isinstance(db, dict)
                or not set(db) <= {"database_url", "connect_factory"}))):
        counts["blocked_count"] = 1
        return counts
    from modules.charlie.executive_store import _ceo_lease, _ceo_scope, _ceo_command_guard
    from modules.charlie import admin_work
    if not _ceo_lease(lease):
        counts["blocked_count"] = 1
        return counts
    scope = policy_contract.get("scope")
    try:
        scope_hash = _ceo_scope(scope, lease["binding_id"])
        if (scope_hash != lease["policy_scope_sha256"]
                or policy_contract.get("scope_sha256") != scope_hash
                or not isinstance(policy_contract.get("policy_id"), str)
                or "github_pr_scope_read" not in scope["allowed_capabilities"]
                or admin_work.ADMIN_TASK_RESOURCE not in scope["allowed_resource_ids"]
                or not scope["allowed_goal_ids"]):
            raise ValueError("ceo_admin_scope_denied")
    except (TypeError, ValueError, KeyError):
        counts["blocked_count"] = 1
        return counts
    db = dict(db or {})
    operation_invoked = False
    try:
        remaining = guard.remaining_seconds()
        if type(remaining) not in (int, float) or not math.isfinite(remaining) or remaining < 75:
            counts["deferred_count"] = 1
            return counts
        if guard() is not True:
            counts["blocked_count"] = 1
            return counts
        from modules.charlie.email_store import transaction
        with transaction(read_only=False, **db) as cursor:
            current = _ceo_command_guard(cursor, lease)
            if (current.get("policy_id") != policy_contract["policy_id"]
                    or current.get("scope_sha256") != scope_hash or current.get("scope") != scope):
                raise ValueError("ceo_admin_policy_changed")
            columns = ",".join("w." + name for name in admin_work.ITEM_COLUMNS.split(","))
            cursor.execute(f"""select {columns}
                from public.charlie_admin_work_items w
                join public.charlie_executive_goals g on g.goal_id=w.evidence#>>'{{admin_task,goal_id}}'
                where w.binding_id=%(binding)s and w.assigned_agent='charlie-release-auditor'
                  and w.evidence#>>'{{admin_task,version}}'='charlie_admin_task_v1'
                  and w.evidence#>>'{{admin_task,binding_id}}'=%(binding)s
                  and w.evidence#>>'{{admin_task,policy_id}}'=%(policy)s
                  and w.evidence#>>'{{admin_task,type}}'='github_pr_scope_read'
                  and w.evidence#>>'{{admin_task,capability}}'='github_pr_scope_read'
                  and w.evidence#>>'{{admin_task,resource_id}}'=%(resource)s
                  and w.evidence#>>'{{admin_task,effect}}'='read_only'
                  and w.evidence#>>'{{admin_task,goal_id}}'=any(%(goals)s::text[]) and g.status='active'
                  and not (w.evidence ? 'admin_task_recovery')
                  and (w.status='open' or (w.status='in_progress' and exists (
                    select 1 from public.charlie_control_commands c
                    join public.operational_events e on e.idempotency_key=
                      'charlie-ceo:' || %(binding)s || ':' || (c.payload_json#>>'{{lease,generation}}')
                      || ':' || (c.payload_json#>>'{{lease,lease_id}}') || ':interrupted'
                    where c.command_id=w.evidence->>'admin_task_command_id'
                      and c.policy_id=%(policy)s and c.status in ('authorized','running')
                      and c.payload_json->>'version'='charlie_ceo_admin_command_v1'
                      and c.payload_json#>>'{{lease,binding_id}}'=%(binding)s
                      and c.payload_json#>>'{{lease,lease_id}}'<>%(lease_id)s
                      and e.event_type='charlie_ceo_tick_interrupted' and e.aggregate_id=%(binding)s
                      and e.source_record_id=c.payload_json#>>'{{lease,lease_id}}')))
                order by case when w.status='in_progress' then 0 else 1 end,w.updated_at,w.work_item_id
                limit 1""", {"binding": lease["binding_id"], "policy": policy_contract["policy_id"],
                    "resource": admin_work.ADMIN_TASK_RESOURCE, "goals": scope["allowed_goal_ids"],
                    "lease_id": lease["lease_id"]})
            row = cursor.fetchone()
            _ceo_command_guard(cursor, lease)
        if not row:
            return counts
        item = admin_work._item(row)
        task = admin_work.validate_admin_task((item.get("evidence") or {}).get("admin_task"), lease["binding_id"])
        if (row[1] != lease["binding_id"] or item.get("status") not in ("open", "in_progress")
                or item.get("assigned_agent") != admin_work.ADMIN_TASK_AGENT
                or task["policy_id"] != policy_contract["policy_id"] or task["goal_id"] not in scope["allowed_goal_ids"]
                or (item.get("evidence") or {}).get("admin_task_sha256") != admin_work.admin_task_sha256(task)
                or "admin_task_recovery" in (item.get("evidence") or {})):
            raise ValueError("ceo_admin_candidate_changed")
        remaining = guard.remaining_seconds()
        if type(remaining) not in (int, float) or not math.isfinite(remaining) or remaining < 75:
            counts["deferred_count"] = 1
            return counts
        if guard() is not True:
            counts["blocked_count"] = 1
            return counts
        version = admin_work.work_version(item)
        if item["status"] == "in_progress":
            operation_invoked = True
            result, code = admin_work.reconcile_interrupted_admin_task(lease["binding_id"], item["work_item_id"],
                worker_lease=lease, expected_version=version, **db)
            if code >= 500 or result.get("reconciliation_required") is True:
                counts.update(failed_count=1, reconciliation_required=True, lease=dict(lease))
                return counts
            if code < 400 and result.get("success") is True:
                counts["blocked_count"] = int(result.get("status") == "admin_task_outcome_unknown_held")
                counts["processed_count"] = int(result.get("status") == "admin_task_saved_read_reconciled")
            else:
                counts["blocked_count" if code in (403, 409) else "failed_count"] = 1
            return counts
        from modules.charlie.private_tools import execute_admin_task
        operation_invoked = True
        result, code = execute_admin_task(lease["binding_id"], item["work_item_id"],
            worker_lease=lease, expected_version=version, guard=guard, **db)
        if code >= 500 or result.get("reconciliation_required") is True:
            counts.update(failed_count=1, reconciliation_required=True, lease=dict(lease))
            return counts
        if code < 400 and result.get("success") is True and result.get("status") == "admin_task_read_completed":
            counts["processed_count"] = 1
        else:
            counts["blocked_count" if code in (403, 409) else "failed_count"] = 1
        return counts
    except Exception:
        counts["failed_count"] = 1
        if operation_invoked:
            counts.update(reconciliation_required=True, lease=dict(lease))
        return counts




def _deliver_hosted_ceo_notifications(lease=None, *, guard=None, db=None):
    """One fixed private CEO delivery claim per native tick, never a generic sender.

    Parent calls this ONCE before Admin/work. Store owns every claim, source
    authorization, terminal write and matching follow-up; this function owns no
    queue/metadata SQL. UNKNOWN never grants a retry or a second POST.
    """
    import math
    import re
    from uuid import UUID
    counts = dict.fromkeys(("claimed_count", "sent_count", "known_not_sent_count",
                           "uncertain_count", "held_count", "stranded_count"), 0)
    worker = dict.fromkeys(("processed_count", "deferred_count", "failed_count",
                           "blocked_count", "notification_queued_count"), 0)
    safe = {}

    def report(status, *, success=False, reconcile=False, send_attempted=False, **extra):
        return {"success": success, "status": status, "counts": dict(counts),
            "worker_counts": dict(worker), "reconciliation_required": reconcile,
            "retry_permitted": False, "send_attempted": send_attempted,
            "business_completion_claim": False, **safe, **extra}

    def uuid_ok(value):
        try:
            return isinstance(value, str) and str(UUID(value)) == value
        except (ValueError, AttributeError):
            return False

    identity_keys = {"binding_id", "service_id", "source_revision", "instance_id", "process_nonce",
                     "lease_id", "generation", "policy_scope_sha256"}
    if (not isinstance(lease, dict) or set(lease) != identity_keys
            or not isinstance(lease["binding_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,159}", lease["binding_id"])
            or not isinstance(lease["service_id"], str) or not re.fullmatch(r"srv-[a-z0-9]{1,124}", lease["service_id"])
            or not isinstance(lease["source_revision"], str) or not re.fullmatch(r"[0-9a-f]{40}", lease["source_revision"])
            or not isinstance(lease["instance_id"], str) or len(lease["instance_id"]) > 200
            or not re.fullmatch(re.escape(lease["service_id"])+r"-[a-z0-9-]+", lease["instance_id"])
            or not uuid_ok(lease["process_nonce"]) or not uuid_ok(lease["lease_id"])
            or type(lease["generation"]) is not int or not 0 < lease["generation"] < 2**63
            or not isinstance(lease["policy_scope_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", lease["policy_scope_sha256"])
            or not callable(guard) or not callable(getattr(guard, "remaining_seconds", None))
            or (db is not None and (not isinstance(db, dict) or not set(db) <= {"database_url", "connect_factory"}))):
        worker["blocked_count"] = 1
        return report("ceo_delivery_identity_required")

    def remaining():
        try:
            value = guard.remaining_seconds()
            return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
        except Exception:
            return None

    def current(minimum=0):
        value = remaining()
        if value is None or value < minimum:
            return False
        try:
            return guard() is True and remaining() is not None and remaining() >= minimum
        except Exception:
            return False

    if not current():
        worker["blocked_count"] = 1
        return report("ceo_delivery_guard_denied")
    from modules.charlie import executive_store as store
    from modules.charlie.private_policy import private_policy
    from modules.charlie.private_store import stable_id
    from modules.charlie.private_runtime import send_private_telegram_message
    db = dict(db or {})

    def configured_chat():
        policy = private_policy()
        user, chat = policy.get("owner_user_id"), policy.get("owner_chat_id")
        if (policy.get("enabled") is not True or policy.get("single_owner") is not True
                or policy.get("groups_allowed") is not False or not isinstance(user, str)
                or not re.fullmatch(r"[1-9][0-9]{0,23}", user) or not isinstance(chat, str)
                or not re.fullmatch(r"[1-9][0-9]{0,23}", chat)
                or stable_id("OWNER", user, chat) != lease["binding_id"]):
            return None
        return chat

    try:
        chat = configured_chat()
        if chat is None or not current():
            worker["blocked_count"] = 1
            return report("ceo_delivery_owner_not_current")
        reviewed, code = store.reconcile_stranded_private_ceo_outbox(lease, limit=10, **db)
        if (type(code) is not int or code != 200 or not isinstance(reviewed, dict)
                or reviewed.get("success") is not True or reviewed.get("status") != "private_ceo_stranded_reviewed"
                or not isinstance(reviewed.get("items"), list) or len(reviewed["items"]) > 10):
            worker["blocked_count"] = 1
            return report("ceo_delivery_reconciliation_unproven", reconcile=True)
        counts["stranded_count"] = len(reviewed["items"])
        if not current(35):
            worker["deferred_count"] = 1
            return report("ceo_delivery_claim_budget_held")
        claimed, code = store.claim_private_ceo_outbox(lease, limit=1, **db)
        if (type(code) is not int or code != 200 or not isinstance(claimed, dict)
                or claimed.get("success") is not True or claimed.get("status") != "private_ceo_claimed"
                or not isinstance(claimed.get("items"), list) or len(claimed["items"]) > 1):
            worker["blocked_count"] = 1
            return report("ceo_delivery_claim_unproven", reconcile=True)
        if not claimed["items"]:
            return report("ceo_delivery_no_due_notification", success=True)
        item = claimed["items"][0]
        counts["claimed_count"] = 1
        fields = {"outbox_id", "event_type", "payload", "attempt_count", "claim_id", "expected_attempt",
            "claimed_at", "canonical_binding_id", "canonical_chat_id", "private_owner_verified",
            "ownership_only_no_notification_authority", "subject_sha256"}
        if (not isinstance(item, dict) or set(item) != fields
                or not store._ceo_identifier(item.get("outbox_id")) or not uuid_ok(item.get("claim_id"))
                or type(item.get("expected_attempt")) is not int or not 1 <= item["expected_attempt"] <= 5
                or type(item.get("attempt_count")) is not int
                or item.get("attempt_count") != item["expected_attempt"]
                or item.get("canonical_binding_id") != lease["binding_id"] or item.get("canonical_chat_id") != chat
                or item.get("private_owner_verified") is not True
                or item.get("ownership_only_no_notification_authority") is not True
                or not isinstance(item.get("payload"), dict)):
            counts["held_count"] = 1; worker["blocked_count"] = 1
            return report("ceo_delivery_claim_shape_held", reconcile=True)
        safe.update({key: item[key] for key in ("outbox_id", "claim_id", "expected_attempt")})
        payload = item["payload"]
        store._private_ceo_payload(payload, item["event_type"], lease["binding_id"], payload.get("thread_id"), chat)
        if item["subject_sha256"] != store.private_ceo_subject_sha256(item["event_type"], payload):
            raise ValueError("ceo_delivery_subject_changed")
        if not current(20):
            counts["held_count"] = 1; worker["deferred_count"] = 1
            return report("ceo_delivery_pre_send_held", reconcile=True)
        verified, code = store.verify_private_ceo_outbox_claim(lease, item["outbox_id"],
            claim_id=item["claim_id"], expected_attempt=item["expected_attempt"], **db)
        if (type(code) is not int or code != 200 or not isinstance(verified, dict)
                or verified.get("allowed") is not True or verified.get("status") != "private_ceo_current_claim"
                or verified.get("item") != item):
            counts["held_count"] = 1; worker["blocked_count"] = 1
            return report("ceo_delivery_current_claim_held", reconcile=True)
        # Ownership alone is not notification authority. Reuse the actual Root
        # source/scope gate in its existing qualified transaction, before POST.
        with store._private_ceo_transaction(**db) as cursor:
            checked = store._private_ceo_checked_notify(cursor, lease, item["event_type"], payload, chat)
            if (not isinstance(checked, dict) or checked.get("allowed") is not True
                    or checked.get("status") != "ceo_private_read_current" or checked.get("command_id") != payload["command_id"]
                    or checked.get("capability") != "private_ceo_notify" or checked.get("resource_id") != "telegram_private:" + chat
                    or checked.get("subject_sha256") != item["subject_sha256"] or checked.get("model_cost") != "0"
                    or checked.get("model_calls_forbidden") is not True or not store._ceo_identifier(checked.get("policy_id"))):
                raise ValueError("ceo_delivery_notify_denied")
        if configured_chat() != chat or not current(20):
            counts["held_count"] = 1; worker["blocked_count"] = 1
            return report("ceo_delivery_pre_send_held", reconcile=True)
    except Exception:
        counts["held_count"] = int(counts["claimed_count"] > 0)
        worker["blocked_count"] = 1
        return report("ceo_delivery_pre_send_unknown", reconcile=True)

    # One and only one provider invocation. No DB transaction spans this call.
    receipt = None
    sent, unknown, error = False, True, "delivery_uncertain"
    provider_outcome = "unknown"
    try:
        response, code = send_private_telegram_message(chat, payload["private_text"])
        if isinstance(response, dict) and type(code) is int:
            response_chat = response.get("telegram_chat_id")
            valid_chat = type(response_chat) in (str, int) and str(response_chat) == chat
            if (code == 200 and response.get("success") is True and response.get("status") == "private_telegram_sent"
                    and type(response.get("telegram_message_id")) is int and response["telegram_message_id"] > 0
                    and type(response.get("telegram_date")) is int and response["telegram_date"] > 0 and valid_chat):
                receipt = {"telegram_message_id": response["telegram_message_id"], "telegram_chat_id": chat,
                           "telegram_date": response["telegram_date"]}
                sent, unknown, error, provider_outcome = True, False, "", "receipt_observed"
            elif (response.get("success") is False
                    and all(response.get(k) is None for k in ("telegram_message_id", "telegram_chat_id", "telegram_date"))
                    and ((code == 502 and response.get("status") == "private_telegram_rejected")
                        or (code == 503 and response.get("status") == "private_charlie_not_ready"))):
                unknown = False; provider_outcome = "known_not_sent"
                error = "private_telegram_rejected" if code == 502 else "private_telegram_not_ready"
    except Exception:
        pass
    try:
        completed, code = store.complete_private_ceo_outbox(lease, item["outbox_id"],
            claim_id=item["claim_id"], expected_attempt=item["expected_attempt"],
            sent=sent, uncertain=unknown, error_code=error, delivery_receipt=receipt, **db)
        expected_statuses = {"sent"} if sent else {"dead_letter"} if unknown else {"ceo_failed", "dead_letter"}
        if (type(code) is not int or code != 200 or not isinstance(completed, dict)
                or completed.get("success") is not True or completed.get("status") not in expected_statuses
                or completed.get("uncertain") is not unknown
                or completed.get("automatic_resend_allowed") is not (completed.get("status") == "ceo_failed")):
            raise ValueError("ceo_delivery_completion_unproven")
    except Exception:
        counts["uncertain_count"] = 1; worker["failed_count"] = 1
        return report("ceo_delivery_completion_unknown", reconcile=True, send_attempted=True,
            provider_receipt_observed=receipt is not None, provider_outcome=provider_outcome)
    worker["processed_count"] = 1
    if sent:
        counts["sent_count"] = 1
        return report("ceo_private_notification_sent", success=True, send_attempted=True,
            telegram_message_id=receipt["telegram_message_id"], telegram_date=receipt["telegram_date"])
    worker["failed_count"] = 1
    if unknown:
        counts["uncertain_count"] = 1
        return report("ceo_private_notification_unknown_held", reconcile=True,
            send_attempted=True, provider_outcome="unknown")
    counts["known_not_sent_count"] = 1
    return report("ceo_private_notification_not_sent", send_attempted=True, provider_outcome="known_not_sent",
        canonical_retry_state=completed["status"])



def _ceo_delegation_watermark(cursor, binding_id, created_before, excluded=()):
    """Digest actual canonical source versions, including prior-page outcomes."""
    cursor.execute("""select count(*),coalesce(md5(string_agg(md5(jsonb_build_array(
        w.work_item_id,w.binding_id,w.title,w.details,w.status,w.assigned_agent,w.due_at,w.worker_run_id,
        w.evidence->'admin_task',w.evidence->'admin_task_sha256',w.evidence->'ceo_core_command_id',
        w.evidence->'ceo_core_mission_id',w.evidence->'ceo_core_mission_binding',w.evidence->'business_completed',
        m.status,m.title,m.raw_text,m.metadata_json->'ceo_delegation',m.metadata_json->'execution_scope',
        m.metadata_json->'acceptance_criteria',m.metadata_json->'mission_lifecycle',
        m.metadata_json->'ceo_core_execution_wait',m.metadata_json->'ceo_core_preparation',
        c.status,c.payload_json,c.result_json,g.status,g.objective,g.success_metrics_json,g.constraints_json,
        (select coalesce(jsonb_agg(jsonb_build_object('type',v->'type','goal_id',v->'goal_id',
            'source_message_id',v->'source_message_id','request',v->'request','goal',v->'goal',
            'work_item_id',v->'work_item_id','mission_id',v->'mission_id','source_version',v->'source_version') order by ord),'[]'::jsonb)
         from jsonb_array_elements(coalesce(t.open_context_json->'commitments','[]'::jsonb)) with ordinality as x(v,ord)),
        (select coalesce(md5(string_agg(e.event_id||coalesce(e.metadata_json::text,''),'|' order by e.event_id)),'')
         from public.charlie_mission_events e where e.mission_id=m.mission_id
         and e.event_type in ('outcome_evidence_recorded','outcome_handover_recorded'))
        )::text),'|' order by w.work_item_id)),'')
        from public.charlie_admin_work_items w
        left join public.charlie_missions m on m.mission_id=w.evidence->>'ceo_core_mission_id'
        left join public.charlie_control_commands c on c.command_id=w.evidence->>'ceo_core_command_id'
        left join public.charlie_executive_goals g on g.goal_id=w.evidence->'admin_task'->>'goal_id'
        left join public.charlie_conversation_messages sm on sm.message_id=w.source_message_id
        left join public.charlie_conversation_threads t on t.thread_id=sm.thread_id
        where w.binding_id=%(binding)s and w.assigned_agent='core'
        and w.evidence->'admin_task'->>'type'='core_engineering_task'
        and w.created_at<=%(cut)s::timestamptz and not(('AWI:'||w.work_item_id)=any(%(excluded)s::text[]))""",
        {"binding":binding_id,"cut":created_before,"excluded":list(excluded)})
    row=cursor.fetchone()
    if (not isinstance(row,(tuple,list)) or len(row)!=2 or type(row[0]) is not int or row[0]<0
            or not isinstance(row[1],str)):
        raise ValueError("ceo_delegation_source_watermark_unavailable")
    cursor.execute("""select count(*),coalesce(md5(string_agg(md5(jsonb_build_array(
        g.goal_id,g.title,g.objective,g.status,g.success_metrics_json,g.constraints_json,
        c.command_id,c.status,c.payload_json,c.result_json,m.status,m.metadata_json->'ceo_delegation',
        m.metadata_json->'execution_scope',m.metadata_json->'acceptance_criteria',m.metadata_json->'mission_lifecycle',
        m.metadata_json->'ceo_core_execution_wait',m.metadata_json->'ceo_core_preparation',
        (select coalesce(md5(string_agg(e.event_id||coalesce(e.metadata_json::text,''),'|' order by e.event_id)),'')
         from public.charlie_mission_events e where e.mission_id=m.mission_id
         and e.event_type in ('outcome_evidence_recorded','outcome_handover_recorded'))
        )::text),'|' order by g.goal_id,c.command_id)),'')
        from public.charlie_executive_goals g
        join app_private.charlie_executive_worker_state s on s.binding_id=%(binding)s and s.worker_key='charlie-ceo-v1'
        join public.charlie_delegation_policies p on p.policy_id=s.policy_id
        left join public.charlie_control_commands c on c.goal_id=g.goal_id and c.command_type='core_engineering_task'
            and c.payload_json->'mission_binding'->>'source_kind'='executive_goal'
            and c.payload_json->'mission_binding'->>'binding_id'=%(binding)s
        left join public.charlie_missions m on m.mission_id=c.mission_id
        where g.status='active' and jsonb_path_exists(g.constraints_json,'$[*].ceo_engineering')
        and g.goal_id in(select jsonb_array_elements_text(p.scope_json->'allowed_goal_ids'))
        and g.created_at<=%(cut)s::timestamptz and not(('GOAL:'||g.goal_id)=any(%(excluded)s::text[]))""",
        {"binding":binding_id,"cut":created_before,"excluded":list(excluded)})
    goals=cursor.fetchone()
    if (not isinstance(goals,(tuple,list)) or len(goals)!=2 or type(goals[0]) is not int or goals[0]<0
            or not isinstance(goals[1],str)):raise ValueError("ceo_delegation_goal_watermark_unavailable")
    return {"count":row[0]+goals[0],"digest":hashlib.sha256(json.dumps([row,goals],separators=(",",":")).encode()).hexdigest()}


def _ceo_delegation_page(lease, policy_contract, continuation, database_url, connect_factory):
    from modules.charlie.email_store import transaction
    from modules.charlie.executive_store import _ceo_command_guard,_ceo_time
    fields={"version","binding_id","policy_id","scope_hash","source_revision","query",
            "created_before","after_work_item_id","source_watermark"}
    changed=False
    with transaction(database_url=database_url,connect_factory=connect_factory,read_only=False,repeatable_read=True) as cursor:
        current=_ceo_command_guard(cursor,lease)
        if current.get("policy_id")!=policy_contract.get("policy_id") or current.get("scope_sha256")!=policy_contract.get("scope_sha256"):
            raise ValueError("ceo_delegation_policy_changed")
        cursor.execute("select clock_timestamp()")
        now=_ceo_time(cursor.fetchone()[0]); cut=now.isoformat(); after=""
        if continuation is not None:
            valid=(isinstance(continuation,dict) and set(continuation)==fields
                and continuation.get("version")=="charlie_ceo_delegation_page_v1"
                and continuation.get("binding_id")==lease["binding_id"]
                and continuation.get("policy_id")==current["policy_id"]
                and continuation.get("scope_hash")==current["scope_sha256"]
                and continuation.get("source_revision")==lease["source_revision"]
                and continuation.get("query")=="core_owned_work_by_source_id_v2"
                and isinstance(continuation.get("after_work_item_id"),str))
            if valid:
                try:
                    before=_ceo_time(continuation["created_before"])
                    valid=0<=(now-before).total_seconds()<=86400
                except (ValueError,TypeError):valid=False
            if valid:
                observed=_ceo_delegation_watermark(cursor,lease["binding_id"],continuation["created_before"])
                valid=observed==continuation["source_watermark"]
            if valid:
                cut=continuation["created_before"];after=continuation["after_work_item_id"]
            else:changed=True
        cursor.execute("""select source_id,status,updated_at,worker_run_id from (
            select 'AWI:'||work_item_id source_id,status,updated_at,worker_run_id
            from public.charlie_admin_work_items where binding_id=%(binding)s and assigned_agent='core'
            and evidence->'admin_task'->>'type'='core_engineering_task' and created_at<=%(cut)s::timestamptz
            union all select 'GOAL:'||goal_id,status,updated_at,null::text from public.charlie_executive_goals
            where goal_id=any(%(goals)s::text[]) and status='active' and created_at<=%(cut)s::timestamptz
            and jsonb_path_exists(constraints_json,'$[*].ceo_engineering')
            ) owned where source_id>%(after)s order by source_id asc limit 11""",
            {"binding":lease["binding_id"],"cut":cut,"after":after,"goals":current["scope"]["allowed_goal_ids"]})
        rows=cursor.fetchall()
        selected=rows[:10]
        outside=_ceo_delegation_watermark(cursor,lease["binding_id"],cut,[row[0] for row in selected])
    return {"rows":selected,"has_more":len(rows)>10,"created_before":cut,"source_changed":changed,
            "outside_watermark":outside,"after":after}


def reconcile_ceo_delegated_work(lease, policy_contract, *, guard, database_url=None,
        connect_factory=None, candidates=(), continuation=None):
    """One fixed canonical CORE page; candidates are hints and never authority."""
    import math
    from modules.charlie.executive_store import _ceo_lease,_ceo_command_guard
    from modules.charlie.admin_work import get_work_item,work_version,reconcile_core_worker_result
    from modules.charlie.private_tools import execute_admin_task
    from modules.charlie.email_store import transaction
    counts={"processed_count":0,"deferred_count":0,"failed_count":0,"blocked_count":0,"notification_queued_count":0}
    result={"success":False,"reconciliation_required":False,"counts":counts,"work":[],
        "scope_complete":False,"continuation":None,"source_changed":False}
    if (not _ceo_lease(lease) or not isinstance(policy_contract,dict) or not callable(guard)
            or not callable(getattr(guard,"remaining_seconds",None))):
        return {**result,"status":"ceo_delegation_current_guard_required"}
    try:
        remaining=guard.remaining_seconds()
        if type(remaining) not in (int,float) or not math.isfinite(remaining) or remaining<10 or guard() is not True:
            return {**result,"status":"ceo_delegation_deadline_held"}
        capabilities=policy_contract.get("scope",{}).get("allowed_capabilities",[])
        if "core_engineering_task" not in capabilities:
            return {**result,"success":True,"scope_complete":True,"status":"core_capability_not_selected"}
        page=_ceo_delegation_page(lease,policy_contract,continuation,database_url,connect_factory)
        result["source_changed"]=page["source_changed"]
        last_processed=page["after"]
        budget_stopped=False
        for row in page["rows"]:
            if guard() is not True or guard.remaining_seconds()<10:
                budget_stopped=True
                break
            if row[0].startswith("GOAL:"):
                if guard.remaining_seconds()<45:
                    counts["deferred_count"]+=1;budget_stopped=True;break
                state,code=_reconcile_ceo_goal_delegation(lease,row[0][5:],guard=guard,database_url=database_url,
                    connect_factory=connect_factory)
                if code>=500 or state.get("reconciliation_required") is True:
                    result["reconciliation_required"]=True;result["status"]=state.get("status","ceo_goal_unknown")
                    result["work"].append(state);return result
                counts["processed_count"]+=1;result["work"].append(state);last_processed=row[0]
                continue
            work_id=row[0][4:] if row[0].startswith("AWI:") else row[0]
            loaded,code=get_work_item(lease["binding_id"],work_id,database_url=database_url,
                connect_factory=connect_factory,read_bounded=True)
            if code>=400:
                raise ValueError("ceo_delegation_canonical_work_unavailable")
            item=loaded.get("work_item") or {};evidence=item.get("evidence") or {};task=evidence.get("admin_task") or {}
            base={"type":"core_engineering_task","work_item_id":work_id,"goal_id":task.get("goal_id"),
                "resource_id":task.get("resource_id"),"source_message_id":(evidence.get("ceo_core_mission_binding") or {}).get("source_message_id"),
                "source_version":work_version(item),"verified_outcome":False}
            if item.get("status")=="open" or (evidence.get("ceo_core_command_id") and not evidence.get("ceo_core_dispatch_linked")):
                if guard.remaining_seconds()<75:
                    counts["deferred_count"]+=1
                    budget_stopped=True
                    break
                else:
                    state,code=execute_admin_task(lease["binding_id"],work_id,worker_lease=lease,
                        expected_version=work_version(item),guard=guard,database_url=database_url,connect_factory=connect_factory)
                    if code>=500 or state.get("reconciliation_required") is True:
                        result["reconciliation_required"]=True;result["status"]=state.get("status","core_dispatch_unknown")
                        result["work"].append({**base,**state});return result
                    counts["processed_count" if state.get("success") is True else "blocked_count"]+=1
            else:
                state,code=reconcile_core_worker_result(lease["binding_id"],work_id,worker_lease=lease,
                    database_url=database_url,connect_factory=connect_factory)
                if code>=500 or state.get("reconciliation_required") is True:
                    result["reconciliation_required"]=True;result["status"]=state.get("status","core_reconciliation_unknown")
                    result["work"].append({**base,**state});return result
                counts["processed_count"]+=1
            refreshed, refreshed_code=get_work_item(lease["binding_id"],work_id,database_url=database_url,
                connect_factory=connect_factory,read_bounded=True)
            if refreshed_code>=400:raise ValueError("ceo_delegation_final_work_version_unknown")
            base["source_version"]=work_version(refreshed.get("work_item") or {})
            result["work"].append({**base,**state})
            last_processed=row[0]
        with transaction(database_url=database_url,connect_factory=connect_factory,read_only=False,repeatable_read=True) as cursor:
            _ceo_command_guard(cursor,lease)
            outside=_ceo_delegation_watermark(cursor,lease["binding_id"],page["created_before"],[row[0] for row in page["rows"]])
            watermark=_ceo_delegation_watermark(cursor,lease["binding_id"],page["created_before"])
        if outside!=page["outside_watermark"]:
            return {**result,"success":True,"source_changed":True,"work":[],"status":"ceo_delegation_source_changed_restart_required"}
        if page["has_more"] or budget_stopped:
            result["continuation"]={"version":"charlie_ceo_delegation_page_v1","binding_id":lease["binding_id"],
                "policy_id":policy_contract["policy_id"],"scope_hash":policy_contract["scope_sha256"],
                "source_revision":lease["source_revision"],"query":"core_owned_work_by_source_id_v2",
                "created_before":page["created_before"],"after_work_item_id":last_processed,"source_watermark":watermark}
        result.update(success=True,status="ceo_delegation_page_reconciled",scope_complete=not page["has_more"] and not budget_stopped and not page["source_changed"],
            coverage_created_before=page["created_before"])
        return result
    except Exception as exc:
        return {**result,"status":"ceo_delegation_unknown","reconciliation_required":True,
            "retry_permitted":False,"error_type":type(exc).__name__}



def _reconcile_ceo_goal_delegation(lease,goal_id,*,guard,database_url=None,connect_factory=None):
    from modules.charlie.email_store import transaction
    from modules.charlie.executive_store import (reserve_ceo_goal_delegation,ceo_core_reserved_mission,
        ceo_core_mission_operation,bind_ceo_goal_mission,verify_ceo_core_command_cursor,_ceo_command_guard,_ceo_core_retained_progress)
    base={"type":"core_engineering_task","source_kind":"executive_goal","source_work_id":goal_id,
        "work_item_id":None,"goal_id":goal_id,"source_message_id":None,"verified_outcome":False}
    reserved=None
    try:
        if guard() is not True:raise RuntimeError("ceo_goal_guard_unknown")
        with transaction(database_url=database_url,connect_factory=connect_factory,read_only=False) as cursor:
            reserved=reserve_ceo_goal_delegation(cursor,lease,goal_id)
        base.update(command_id=reserved["command_id"],mission_id=reserved["mission_id"],
            resource_id=reserved["task"]["resource_id"],source_version=reserved["mission_binding"]["source_version"])
        stored,code=ceo_core_mission_operation(lease,operation="record",mission=ceo_core_reserved_mission(reserved),
            database_url=database_url,connect_factory=connect_factory)
        if code>=400:raise RuntimeError("ceo_goal_mission_commit_unknown")
        with transaction(database_url=database_url,connect_factory=connect_factory,read_only=False) as cursor:
            bind_ceo_goal_mission(cursor,lease,reserved)
            authority=verify_ceo_core_command_cursor(cursor,reserved["mission_id"],reserved["command_id"],phase="reconcile")
            if authority.get("allowed") is not True:
                if authority.get("reconciliation_required") is True:raise RuntimeError("ceo_goal_authority_unknown")
                return {**base,"success":True,"status":"waiting_authority","next_action":authority.get("status")},200
            cursor.execute("select status,metadata_json from public.charlie_missions where mission_id=%(id)s",{"id":reserved["mission_id"]})
            mission=cursor.fetchone();metadata=mission[1] if mission and isinstance(mission[1],dict) else {}
            life=metadata.get("mission_lifecycle") if isinstance(metadata.get("mission_lifecycle"),dict) else {}
            complete=(life.get("handover_status")=="VALID_HANDOVER" and life.get("lifecycle_state")=="BUSINESS_COMPLETE"
                and life.get("business_complete") is True and life.get("mission_id")==reserved["mission_id"]
                and life.get("remaining_acceptance_rows")==[] and life.get("terminal_can_close_business") is False)
            proof=None
            if complete:
                cursor.execute("""select event_id,metadata_json from public.charlie_mission_events
                    where mission_id=%(mission)s and event_type='outcome_handover_recorded'
                    and metadata_json->>'handover_id'=%(handover)s order by created_at asc limit 2""",
                    {"mission":reserved["mission_id"],"handover":life.get("handover_id")})
                rows=cursor.fetchall()
                if len(rows)==1 and rows[0][1]==life:proof=rows[0][0]
            if proof:
                outcome={"status":"business_complete","mission_id":reserved["mission_id"],
                    "outcome_evidence_id":proof,"handover_digest":life["handover_digest"]}
                cursor.execute("""update public.charlie_control_commands set status='succeeded',result_json=%(result)s::jsonb,
                    completed_at=coalesce(completed_at,clock_timestamp()) where command_id=%(id)s
                    and status in ('authorized','running','succeeded') returning command_id""",
                    {"id":reserved["command_id"],"result":json.dumps(outcome)})
                if cursor.fetchone()!=(reserved["command_id"],):raise RuntimeError("ceo_goal_outcome_commit_unknown")
                _ceo_command_guard(cursor,lease)
                return {**base,"success":True,"status":"business_complete","verified_outcome":True,
                    "outcome_evidence_id":proof,"next_action":""},200
            hold=life.get("hold") if isinstance(life.get("hold"),dict) else {}
            progress=_ceo_core_retained_progress(metadata,reserved["mission_id"],reserved["command_id"]) or {}
            next_action=hold.get("next_safe_action") or progress.get("next_action") or life.get("next_safe_stage") or (
                "Await qualified scoped-new CORE pickup and priced/test-supported configured execution." if mission and mission[0]=="new"
                else "Await governed technical stages and producer-bound domain verification.")
            outcome={**progress,"status":progress.get("status","waiting_domain_outcome"),"mission_id":reserved["mission_id"],
                "technical_status":mission[0] if mission else "unknown","next_action":str(next_action)[:1000]}
            cursor.execute("""update public.charlie_control_commands set result_json=%(result)s::jsonb
                where command_id=%(id)s and status in ('authorized','running')
                and result_json is distinct from %(result)s::jsonb returning command_id""",
                {"id":reserved["command_id"],"result":json.dumps(outcome)})
            _ceo_command_guard(cursor,lease)
            return {**base,**outcome,"success":True},200
    except ValueError as exc:
        if reserved is not None:
            return {**base,"success":False,"status":"ceo_goal_saved_boundary_reconciliation_required",
                "reconciliation_required":True,"retry_permitted":False,"error_type":type(exc).__name__},503
        return {**base,"success":True,"status":"waiting_qualified_goal_facts","next_action":str(exc)},200
    except Exception as exc:
        return {**base,"success":False,"status":"ceo_goal_delegation_unknown","reconciliation_required":True,
            "retry_permitted":False,"error_type":type(exc).__name__},503
