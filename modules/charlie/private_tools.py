"""Typed, policy-bounded tools exposed to the private CHARLIE runtime."""

from __future__ import annotations

import os
import re

from modules.charlie.block_adjudication import adjudicate_block
from modules.charlie.executive_store import executive_scorecard
from modules.charlie.executive_store import list_capability_trust
from modules.charlie.improvement_analyst import analyst_scorecard
from modules.charlie.mission_store import (
    BOOTSTRAP_PORTFOLIO_ADMISSION, BOOTSTRAP_PORTFOLIO_MISSION_ID,
    get_mission, list_missions, mission_status_summary, record_mission,
    transition_mission_review_state, update_mission_status,
)
from modules.charlie.owner_approval_inbox import list_owner_approval_inbox
from modules.charlie.runner_control import runner_status
from modules.beacon.workforce import beacon_workforce_scorecard
from modules.orders.order_read import get_order_detail, get_order_operator_summary, list_orders
from modules.sales.sam_live_stock_sales_pack import prepare_live_stock_sales_pack
from modules.sales.sam_conversation_state import plan_live_stock_next_action
from modules.orders.order_intake_service import get_intake_context
from modules.sales.sam_live_stock_runtime import load_chatwoot_conversation_history
from modules.beacon.post_composer import build_beacon_caption_suggestions
from modules.pig_weights.pig_weights_service import get_pig_detail, get_sales_availability
from modules.sales.conversation_learning import live_stock_learning_scorecard
from modules.charlie.agent_runtime import delegate_to_agent
from modules.charlie.shadow_control_tower_input import handle_shadow_control_tower_input
from modules.charlie.mission_identity import extract_mission_ids, has_malformed_mission_id
from modules.charlie.private_policy import is_authenticated_private_action_context
from modules.charlie.portfolio_classification import classify_legacy_portfolio
from modules.charlie.control_tower_feedback import handle_control_tower_feedback
from modules.charlie.admin_work import (create_work_item, list_work_items, complete_work_item,
    record_worker_result, get_work_item, claim_worker_run, work_version,
    claim_typed_worker_run, record_typed_worker_result, ADMIN_TASK_CAPABILITY)


TOOL_FOR_INTENT = {
    "read_email_feedback": "email_feedback_read",
    "record_email_feedback": "email_feedback_record",
    "read_email_admin": "email_admin",
    "executive_brief": "executive_brief", "read_core_status": "core_status", "read_queue": "queue",
    "read_blocked": "blocked", "read_mission": "mission", "read_workforce": "workforce",
    "read_analyst": "analyst", "read_decisions": "decisions", "create_mission": "create_mission",
    "approve_mission": "approve_mission", "pause_mission": "pause_mission", "reject_mission": "reject_mission",
    "send_back_mission": "send_back_mission",
    "read_business_status": "business_status", "read_sam_status": "sam_status",
    "read_beacon_status": "beacon_status", "read_orders_status": "orders_status",
    "read_farm_status": "farm_status",
    "read_pig": "pig",
    "read_order": "order", "prepare_order_pack": "order_pack",
    "prepare_beacon_draft": "beacon_draft", "read_trust": "trust",
    "read_sam_conversation": "sam_conversation",
    "observe_shadow_control_tower": "shadow_control_tower_input",
    "reconcile_control_tower_feedback": "control_tower_feedback",
    "classify_portfolio_baseline": "portfolio_classification",
    "read_admin_work_items": "admin_work_list", "create_admin_work_item": "admin_work_create",
    "complete_admin_work_item": "admin_work_complete",
    "read_admin_work_item": "admin_work_read", "resume_admin_work_item": "admin_work_resume",
}


def execute_private_tool(intent_type, args, runtime_context=None):
    if (isinstance(runtime_context, dict) and "ceo_worker_lease" in runtime_context
            and str(intent_type).startswith("read_")):
        return _execute_ceo_bounded_read(intent_type, args or {}, runtime_context)
    tool = TOOL_FOR_INTENT.get(intent_type)
    if not tool:
        return {"success": False, "status": "tool_not_available", "summary": "That action is not available through CHARLIE yet."}, 400
    if tool in {"email_feedback_read", "email_feedback_record"}:
        return _email_feedback(tool, args or {}, runtime_context)
    if tool == "farm_status":
        return _farm_status(args or {}, runtime_context=runtime_context)
    if tool == "pig":
        return _pig(args or {}, runtime_context=runtime_context)
    if tool == "shadow_control_tower_input":
        return handle_shadow_control_tower_input(args or {}, runtime_context=runtime_context)
    if tool == "control_tower_feedback":
        return handle_control_tower_feedback(args or {}, runtime_context=runtime_context)
    if tool == "create_mission":
        return _create_mission(args or {}, runtime_context=runtime_context)
    if tool == "portfolio_classification":
        return _classify_portfolio(args or {}, runtime_context=runtime_context)
    if tool.startswith("admin_work_"):
        return _admin_work(tool, args or {}, runtime_context=runtime_context)
    if tool == "email_admin":
        import os
        if os.environ.get("CHARLIE_EMAIL_ENABLED") != "1":
            return {"success": False, "status": "email_admin_not_activated",
                "summary": "The Gmail Admin loop is not activated yet. Your existing CHARLIE work remains available."}, 503
        from modules.charlie.email_store import email_brief
        from modules.charlie.email_runtime import configured_binding, oauth_config
        from modules.charlie.gmail_client import GmailError
        try:
            oauth_config()
            binding = configured_binding()
        except GmailError:
            return {"success": False, "status": "email_configuration_unavailable",
                "summary": "The Gmail connection configuration needs repair. I have not claimed a fresh inbox review."}, 503
        if not isinstance(runtime_context, dict) or runtime_context.get("binding_id") != binding:
            return {"success": False, "status": "email_owner_binding_required",
                "summary": "Use the authenticated owner's private CHARLIE conversation."}, 403
        result = email_brief(binding)
        return result, 200 if result.get("success") else 503
    return globals()[f"_{tool}"](args or {})


def _email_feedback(tool, args, runtime_context):
    """Fixed private email feedback, bound again to the delivered canonical card."""
    context = runtime_context if isinstance(runtime_context, dict) else {}
    if (not context.get("binding_id") or not context.get("telegram_chat_id")
            or type(context.get("telegram_message_id")) is not int
            or context["telegram_message_id"] <= 0):
        return {"success": False, "status": "email_feedback_delivery_required"}, 403
    from modules.charlie.admin_work import resolve_email_feedback, record_email_feedback
    parameters = {"work_item_id": args.get("work_item_id") or "",
        "expected_version": args.get("expected_version") or ""}
    if tool == "email_feedback_record":
        if not context.get("source_message_id"):
            return {"success": False, "status": "email_feedback_owner_message_required"}, 403
        return record_email_feedback(context["binding_id"], context["telegram_chat_id"],
            context["telegram_message_id"], **parameters,
            owner_message_id=context["source_message_id"],
            kind=args.get("kind"), note=args.get("note") or "")
    return resolve_email_feedback(context["binding_id"], context["telegram_chat_id"],
        context["telegram_message_id"], **parameters)


def _admin_work(tool, args, runtime_context=None):
    context = runtime_context if isinstance(runtime_context, dict) else {}
    binding_id = str(context.get("binding_id") or "").strip()
    if not binding_id:
        return {"success": False, "status": "private_owner_binding_required",
                "summary": "I could not verify your private CHARLIE owner binding."}, 403
    # This key is supplied only by the hosted owner after its current fence
    # guard. Public tool args cannot choose a bounded/unbounded execution plane.
    bounded = "ceo_worker_lease" in context
    if bounded and (not isinstance(context["ceo_worker_lease"], dict)
            or context["ceo_worker_lease"].get("binding_id") != binding_id
            or not context["ceo_worker_lease"].get("lease_id")):
        return {"success": False, "status": "admin_read_current_owner_guard_required"}, 403
    if tool == "admin_work_create":
        if str(args.get("worker_type") or "") == "core_engineering_task":
            from modules.charlie.executive_store import prepare_ceo_core_task_descriptor
            prepared = prepare_ceo_core_task_descriptor(binding_id, context.get("source_message_id"),
                arguments=args.get("arguments"),title=args.get("title"),instructions=args.get("instructions"))
            if prepared.get("allowed") is not True:
                return {"success": False, "status": prepared.get("status", "core_task_policy_required"),
                    "summary": "The exact retained engineering specification and current policy must be qualified."}, 403
            result, status = create_work_item(binding_id, context.get("source_message_id"),
                prepared["task_descriptor"]["arguments"]["title"], details=args.get("details"), task_descriptor=prepared["task_descriptor"],
                next_action="Await policy-bound governed CORE preparation and verified domain outcome.")
            if result.get("success"):
                result["summary"] = "The typed CORE engineering responsibility is retained; execution and its domain outcome remain unverified."
            return result, status
        if args.get("worker_type") == ADMIN_TASK_CAPABILITY:
            try:
                from modules.charlie.executive_store import prepare_ceo_admin_task_descriptor
                from modules.charlie.admin_work import ADMIN_TASK_RESOURCE
                prepared = prepare_ceo_admin_task_descriptor(binding_id, context.get("source_message_id"),
                    capability=ADMIN_TASK_CAPABILITY, resource_id=ADMIN_TASK_RESOURCE,
                    arguments={"repository": args.get("repository"),
                               "pull_request_number": args.get("pull_request_number")})
            except Exception:
                return {"success": False, "status": "admin_task_policy_binding_unavailable"}, 503
            if not isinstance(prepared, dict) or prepared.get("allowed") is not True:
                return {"success": False, "status": "admin_task_policy_binding_required",
                        "summary": "The exact current owner policy and goal must be bound before this task can be retained."}, 403
            result, status = create_work_item(binding_id, context.get("source_message_id"),
                args.get("title"), details=args.get("details"), task_descriptor=prepared.get("task_descriptor"),
                next_action="Await the current policy-bound hosted read-only task executor.")
            if result.get("success"):
                result["summary"] = "The policy-bound read-only PR task is retained; no read, delivery or release is claimed yet."
            return result, status
        if "task_descriptor" in args:
            result, status = create_work_item(binding_id, context.get("source_message_id"),
                args.get("title"), details=args.get("details"), task_descriptor=args.get("task_descriptor"),
                next_action="Await the current policy-bound hosted read-only task executor.")
            if result.get("success"):
                result["summary"] = "The typed read-only task proposal is retained; no worker action or delivery is claimed."
            return result, status
        worker_type = str(args.get("worker_type") or "")
        worker_id = "charlie-release-auditor" if worker_type == "release_pr_scope_review" else "charlie"
        result, status = create_work_item(
            binding_id, context.get("source_message_id"), args.get("title"), details=args.get("details"),
            assigned_agent=worker_id, next_action=("Run the delegated read-only release-scope review."
                if worker_id == "charlie-release-auditor" else "Track this commitment; no specialist execution is assigned."),
        )
        if result.get("success"):
            item = result.get("work_item") or {}
            if worker_id == "charlie-release-auditor" and item.get("created"):
                return _run_admin_review(binding_id, item["work_item_id"], context)
            if not item.get("created"):
                readback, code = get_work_item(binding_id, item["work_item_id"])
                return _admin_summary(readback), code
            if result.get("success"):
                item = result.get("work_item") or item
                result["summary"] = (f"I recorded {item.get('work_item_id')}: {item.get('title')}. "
                    + (f"{(item.get('worker_result') or {}).get('direct_answer') or 'The assigned worker returned a verified result.'}"
                       if item.get("status") == "done" else f"It is {item.get('status')}; next: {item.get('next_action')}"))
        return result, status
    if tool in {"admin_work_read", "admin_work_resume"}:
        if tool == "admin_work_resume":
            retained, code = get_work_item(binding_id, args.get("work_item_id"), read_bounded=bounded)
            if code >= 400:
                return retained, code
            if "admin_task" in ((retained.get("work_item") or {}).get("evidence") or {}):
                retained["summary"] = "This typed task requires its current policy-bound hosted worker; no legacy review was run."
                return retained, 409
            return _run_admin_review(binding_id, args.get("work_item_id"), context,
                                     expected_version=args.get("expected_version") or "")
        result, status = get_work_item(binding_id, args.get("work_item_id"), read_bounded=bounded)
        return _admin_summary(result), status
    if tool == "admin_work_list":
        result, status = list_work_items(binding_id, include_closed=bool(args.get("include_closed")), read_bounded=bounded)
        if result.get("success"):
            result["summary"] += "\nSay `complete AWI-ID` when one is finished."
        return result, status
    if tool == "admin_work_complete":
        result, status = complete_work_item(binding_id, args.get("work_item_id"))
        if result.get("success"):
            result["summary"] = f"Closed {result['work_item']['work_item_id']}: {result['work_item']['title']}."
        return result, status
    return {"success": False, "status": "admin_work_action_unknown"}, 400


def _admin_summary(result):
    item = result.get("work_item") or {}
    if item:
        answer = (item.get("worker_result") or {}).get("direct_answer") or ""
        source = item.get("worker_result") or {}
        if source.get("source_rate_limited"):
            answer = "GitHub's API allowance is exhausted; this review remains open."
            if source.get("source_retry_at"):
                answer += f" Provider reset: {source['source_retry_at']}."
        result["summary"] = (f"{item['work_item_id']} | {item['status']} | {item['title']}\n"
                             f"{answer}\nNext: {item['next_action']}").strip()
        if (item["status"] in {"waiting_external", "waiting_owner"}
                and item["assigned_agent"] == "charlie-release-auditor"
                and "admin_task" not in (item.get("evidence") or {})):
            result["reply_markup"] = {"inline_keyboard": [[{
                "text": "Retry read-only review", "callback_data": f"aw:{item['work_item_id']}:{work_version(item)}",
            }]]}
    return result


def _run_admin_review(binding_id, work_item_id, context, *, expected_version=""):
    claimed, status = claim_worker_run(binding_id, work_item_id, expected_version=expected_version)
    if status >= 400:
        return _admin_summary(claimed), status
    item = claimed["work_item"]
    delegated, code = delegate_to_agent("charlie-release-auditor", {
        "goal": "Check the changed-file scope of CHARLIE Release 1 PR #1498; this is not release authorization.",
        "question": item["details"], "capability": "render_release_pr_scope",
        "known_context": {"repository": "Crewless9086/amadeus-pig-tracking-system", "pull_request_number": 1498},
        "required_freshness": "live",
    }, intent_id=context.get("intent_id") or "", recorder=context.get("recorder"), event_sink=context.get("event_sink"))
    saved, status = record_worker_result(binding_id, work_item_id, agent_id="charlie-release-auditor",
        result=delegated, verified=code < 400, expected_run_id=claimed["run_claim"],
        next_action=("Scope review completed. Release approval remains separate."
            if delegated.get("release_gate_passed") else "Retry the read-only scope review after source/scope reconciliation."))
    if status >= 400:
        return saved, status
    readback, status = get_work_item(binding_id, work_item_id)
    if status >= 400:
        return {"success": False, "status": "work_item_result_readback_failed",
                "summary": "The result was saved, but independent ledger readback failed. I cannot confirm completion."}, 503
    return _admin_summary(readback), status


def execute_admin_task(binding_id, work_item_id, *, worker_lease=None, expected_version="",
                       guard=None, database_url=None, connect_factory=None):
    """Fixed hosted-worker entry; not a new Telegram intent or arbitrary executor."""
    import math
    from modules.charlie.executive_store import _ceo_lease
    if (not _ceo_lease(worker_lease) or worker_lease["binding_id"] != binding_id
            or not callable(guard) or not callable(getattr(guard, "remaining_seconds", None))):
        return {"success": False, "status": "admin_task_current_guard_required"}, 403
    try:
        remaining = guard.remaining_seconds()
        if (type(remaining) not in (int, float) or not math.isfinite(remaining)
                or remaining < 75 or guard() is not True):
            return {"success": False, "status": "admin_task_current_guard_required"}, 403
    except Exception:
        return {"success": False, "status": "admin_task_current_guard_required"}, 403
    current, loaded_status = get_work_item(binding_id, work_item_id, database_url=database_url,
                                         connect_factory=connect_factory, read_bounded=True)
    if loaded_status >= 400:
        return current, loaded_status
    item = current.get("work_item") or {}
    descriptor = (item.get("evidence") or {}).get("admin_task")
    if isinstance(descriptor, dict) and descriptor.get("type") == "core_engineering_task":
        from modules.charlie.admin_work import claim_core_worker_run, bind_core_worker_mission
        from modules.charlie.executive_store import verify_ceo_core_mission, ceo_core_mission_operation
        if (item.get("evidence") or {}).get("ceo_core_command_id"):
            try:
                from modules.charlie.email_store import transaction
                from modules.charlie.executive_store import resume_ceo_core_dispatch
                with transaction(database_url=database_url, connect_factory=connect_factory, read_only=False) as cursor:
                    claimed = resume_ceo_core_dispatch(cursor, worker_lease, work_item_id)
                claim_status = 200
            except Exception as exc:
                return {"success": False, "status": "core_saved_dispatch_reconciliation_unknown",
                    "reconciliation_required": True, "retry_permitted": False, "error_type": type(exc).__name__}, 503
        else:
            claimed, claim_status = claim_core_worker_run(binding_id, work_item_id,
                worker_lease=worker_lease, expected_version=expected_version,
                database_url=database_url, connect_factory=connect_factory)
        if claim_status >= 400:
            return claimed, claim_status
        try:
            if guard() is not True or guard.remaining_seconds() < 30:
                raise ValueError("core_dispatch_deadline_reconciliation_required")
            args = claimed["task"]["arguments"]
            mission = {"mission_id": claimed["mission_id"], "status": "new", "title": args["title"],
                "raw_text": args["instructions"], "mission_type": "engineering preparation", "approval_level": "LEVEL 3",
                "metadata": {"ceo_delegation": claimed["mission_binding"], "owner_work": True,
                    "created_from": "charlie_ceo_typed_delegation", "execution_scope": {
                        "repository": args["repository"], "allowed_paths": args["requested_paths"],
                        "forbidden_actions": ["merge", "deploy", "production_write", "permission_change", "payment"]},
                    "acceptance_criteria": args["acceptance_criteria"], "model_cost_limit": args["model_cost_limit"]}}
            stored, store_status = ceo_core_mission_operation(worker_lease,operation="record",mission=mission,
                database_url=database_url,connect_factory=connect_factory)
            if store_status >= 400:
                return {"success": False, "status": "core_mission_intake_held", "next_action": stored.get("status"),
                    "mission_id": claimed["mission_id"], "command_id": claimed["command_id"],
                    "reconciliation_required": store_status >= 500, "retry_permitted": False}, store_status
            bound, bind_status = bind_core_worker_mission(binding_id, work_item_id, claimed["mission_id"],
                worker_lease=worker_lease, command_id=claimed["command_id"],
                database_url=database_url, connect_factory=connect_factory)
            if bind_status >= 400:
                return bound, bind_status
            loaded, code = ceo_core_mission_operation(worker_lease,operation="get",mission_id=claimed["mission_id"],
                database_url=database_url,connect_factory=connect_factory)
            canonical = loaded.get("mission") if isinstance(loaded, dict) else None
            if code >= 400 or not isinstance(canonical, dict):
                raise ValueError("core_canonical_mission_reload_unknown")
            current_authority = verify_ceo_core_mission(canonical, phase="dispatch",database_url=database_url,
                                                       connect_factory=connect_factory)
            if current_authority.get("allowed") is not True:
                unknown=current_authority.get("reconciliation_required") is True
                return {"success": False, "status": "core_mission_authority_unknown" if unknown else "core_mission_waiting_authority",
                    "mission_id": claimed["mission_id"],"next_action": current_authority.get("status"),
                    "command_id": claimed["command_id"],"reconciliation_required":unknown,"retry_permitted":False},503 if unknown else 403
            if guard() is not True:
                raise RuntimeError("core_dispatch_guard_unknown")
            from modules.charlie.admin_work import mark_core_worker_queued
            mark_core_worker_queued(binding_id, work_item_id, claimed["mission_id"],worker_lease=worker_lease,
                command_id=claimed["command_id"],database_url=database_url,connect_factory=connect_factory)
            return {"success": True, "status": "core_mission_ready_for_scoped_pickup", "mission_id": claimed["mission_id"],
                "command_id": claimed["command_id"], "business_completed": False,
                "next_action": "Await source-qualified scoped-new CORE pickup, priced model reservation and canonical domain outcome."}, 200
        except Exception as exc:
            return {"success": False, "status": "core_dispatch_unknown", "reconciliation_required": True,
                "retry_permitted": False, "mission_id": claimed["mission_id"], "command_id": claimed["command_id"],
                "error_type": type(exc).__name__}, 503
    claimed, status = claim_typed_worker_run(binding_id, work_item_id,
        worker_lease=worker_lease, expected_version=expected_version,
        database_url=database_url, connect_factory=connect_factory)
    if status >= 400:
        return claimed, status
    try:
        remaining = guard.remaining_seconds()
        current = (type(remaining) in (int, float) and math.isfinite(remaining)
            and remaining >= 65 and guard() is True)
    except Exception:
        current = False
    if not current:
        return {"success": False, "status": "admin_task_claim_held_reconciliation_required",
            "reconciliation_required": True, "retry_permitted": False,
            "lease": dict(worker_lease), "command_id": claimed["command_id"],
            "work_item_id": work_item_id, "run_claim": claimed["run_claim"]}, 409
    task = claimed["task"]
    delegated, code = delegate_to_agent("charlie-release-auditor", {
        "goal": "Read stable pull-request metadata and changed-file scope; no release authorization.",
        "capability": ADMIN_TASK_CAPABILITY, "known_context": task["arguments"],
        "required_freshness": "live", "authority": "read_only",
    })
    if code >= 400:
        delegated = {**delegated, "success": False}
    return record_typed_worker_result(binding_id, work_item_id, worker_lease=worker_lease,
        command_id=claimed["command_id"], expected_run_id=claimed["run_claim"], result=delegated,
        database_url=database_url, connect_factory=connect_factory)


def _classify_portfolio(args, runtime_context=None):
    if (not is_authenticated_private_action_context(runtime_context)
            or runtime_context.authentication_scope != "core_private_owner"
            or runtime_context.existing_mission_id != "CMQ-20260813-05"):
        return {"success": False, "status": "portfolio_classification_authentication_required"}, 403
    return classify_legacy_portfolio(args.get("classifications"), args.get("baseline_digest"))


def _core_status(_args):
    summary, ss = mission_status_summary()
    active_result, active_status = list_missions(status="in_progress", limit=5, compact=False)
    local = runner_status(include_git=False, include_ledger=False)
    counts = summary.get("counts") or {}
    cloud_cannot_see_local = bool(os.getenv("RENDER") or os.getenv("RENDER_SERVICE_ID"))
    runner_label = ("local heartbeat not visible from Render" if cloud_cannot_see_local else
                    "healthy" if local.get("process_alive") and local.get("heartbeat_fresh") else local.get("status", "unknown"))
    text = f"CORE: {counts.get('in_progress',0)} active, {counts.get('approved',0)} approved, {counts.get('pr_ready',0)} ready for review, {counts.get('blocked',0)} blocked. Runner: {runner_label}."
    active = active_result.get("missions") or []
    if active:
        lines = []
        for mission in active:
            metadata = mission.get("metadata") or {}
            packet = metadata.get("review_packet") or {}
            progress = metadata.get("progress_pct") or packet.get("progress_pct") or mission.get("progress_pct")
            stage = metadata.get("current_agent") or packet.get("current_agent") or packet.get("responsible_stage") or local.get("current_agent")
            detail = f"{mission.get('title') or mission.get('mission_id')} [{mission.get('mission_id')}]"
            if stage:
                detail += f", stage {stage}"
            if progress is not None:
                detail += f", {progress}% progress"
            lines.append(detail)
        text += " Active now: " + "; ".join(lines) + "."
    elif not cloud_cannot_see_local and local.get("process_alive") and local.get("last_mission_id"):
        text += f" The local runner last reported mission {local['last_mission_id']}, but Supabase currently has no mission marked in_progress."
    else:
        text += " No mission is currently marked in_progress."
    ok = ss < 400 and active_status < 400
    return {"success": ok, "status": "core_status_ready", "summary": text, "counts": counts, "active_missions": active, "runner": local}, 200 if ok else max(ss, active_status)


def _queue(_args):
    result, status = list_missions(status="owner_queue", limit=20, compact=True)
    missions = result.get("missions") or []
    lines = [f"{m.get('status')}: {m.get('title') or m.get('mission_id')} [{m.get('mission_id')}]" for m in missions[:10]]
    return {"success": status < 400, "status": "queue_ready", "summary": "Owner queue:\n" + ("\n".join(lines) or "No owner-work missions are waiting."), "missions": missions}, status


def _blocked(_args):
    result, status = list_missions(status="blocked", limit=20, compact=False)
    missions = result.get("missions") or []
    rows = []
    for mission in missions:
        packet = ((mission.get("metadata") or {}).get("review_packet") or {})
        decision = adjudicate_block(mission)
        rows.append({
            "mission_id": mission.get("mission_id"), "title": mission.get("title"),
            "reason": decision.get("reason") or packet.get("blocked_reason"),
            "owner_required": decision.get("owner_required") is True,
            "responsible_stage": decision.get("target_stage") or packet.get("return_to_stage"),
            "charlie_action": decision.get("action"),
        })
    lines = [f"- {row['title']} [{row['mission_id']}]: {row['reason'] or 'reason unavailable'}; next: {'Charl decision' if row['owner_required'] else row['responsible_stage'] or 'CHARLIE recovery'}" for row in rows]
    return {"success": status < 400, "status": "blocked_ready", "summary": "Blocked missions:\n" + ("\n".join(lines) or "No blocked missions."), "missions": rows}, status


def _mission(args):
    mission_id = str(args.get("mission_id") or "").strip()
    if not mission_id:
        return {"success": False, "status": "mission_id_required", "summary": "Send me the CORE mission ID you want inspected."}, 400
    result, status = get_mission(mission_id)
    mission = result.get("mission") or {}
    if status >= 400 or not mission:
        return {"success": False, "status": "mission_not_found", "summary": f"I could not find CORE mission {mission_id}."}, 404 if status < 500 else status
    packet = ((mission.get("metadata") or {}).get("review_packet") or {})
    metadata = mission.get("metadata") or {}
    progress = metadata.get("progress_pct") or packet.get("progress_pct") or mission.get("progress_pct")
    stage = metadata.get("current_agent") or packet.get("current_agent") or packet.get("responsible_stage") or packet.get("return_to_stage")
    text = f"{mission.get('title') or mission.get('mission_id')} [{mission.get('mission_id')}] is {mission.get('status')}."
    if stage:
        text += f" Current stage: {stage}."
    if progress is not None:
        text += f" Progress: {progress}%."
    if packet.get("blocked_reason"):
        text += f" Blocked because: {packet['blocked_reason']}."
    if packet.get("recommended_next_action"):
        text += f" Recommended next action: {packet['recommended_next_action']}"
    attempts = metadata.get("attempt_count") or packet.get("attempt_count")
    if attempts:
        text += f" Attempts recorded: {attempts}."
    return {"success": status < 400, "status": "mission_ready", "summary": text, "mission": mission}, status


def _workforce(_args):
    summary, ss = mission_status_summary()
    local = runner_status(include_git=False, include_ledger=False)
    runner_label = "healthy" if local.get("process_alive") and local.get("heartbeat_fresh") else local.get("status")
    return {"success": ss < 400, "status": "workforce_ready", "summary": f"Workforce: CORE runner {runner_label}; active missions {(summary.get('counts') or {}).get('in_progress',0)}. Detailed agent training remains on /charlie-agents.", "link": "/charlie-agents"}, 200


def _analyst(_args):
    result, status = analyst_scorecard(limit=50)
    card = result.get("scorecard") or {}
    effectiveness = float(card.get("validated_effectiveness_rate") or 0)
    return {"success": status < 400, "status": "analyst_ready", "summary": f"ANALYST: {card.get('observations',0)} observations, {card.get('pending_proposals',0)} pending proposals, {effectiveness:.0%} validated effectiveness.", "scorecard": card}, status


def _decisions(_args):
    result, status = list_owner_approval_inbox(limit_per_status=10)
    items = result.get("items") or []
    pending = [item for item in items if item.get("status") in {"pending", "send_back"}]
    lines = [f"- {item.get('title')} ({item.get('source_agent')}): {item.get('action_label')}" for item in pending[:8]]
    return {"success": status < 400, "status": "decisions_ready", "summary": f"{len(pending)} decision(s) need review.\n" + "\n".join(lines), "items": pending}, status


def _executive_brief(_args):
    core, _ = _core_status({})
    blocked, _ = _blocked({})
    analyst, _ = _analyst({})
    executive, _ = executive_scorecard()
    summary = f"Executive brief\n{core['summary']}\n{blocked['summary']}\n{analyst['summary']}\nExecutive recoveries open: {executive.get('open_recoveries',0)}; notification failures: {executive.get('notification_failures',0)}."
    return {"success": True, "status": "executive_brief_ready", "summary": summary, "sections": {"core": core, "blocked": blocked, "analyst": analyst, "executive": executive}}, 200


def _sam_status(_args):
    result, status = live_stock_learning_scorecard(limit=500)
    card = result.get("scorecard") or {}
    total = int(card.get("total_events") or card.get("events") or 0)
    edits = int(card.get("owner_edit_events") or card.get("edited_replies") or 0)
    summary = f"SAM livestock learning: {total} captured event(s), {edits} owner edit(s). Owner approval remains active."
    return {"success": status < 400, "status": "sam_status_ready", "summary": summary, "scorecard": card}, status


def _sam_conversation(args):
    conversation_id = str(args.get("conversation_id") or "").strip()
    if not conversation_id:
        return {"success": False, "status": "conversation_id_required", "summary": "Tell me the Chatwoot conversation ID."}, 400
    try:
        intake = get_intake_context(conversation_id)
        history = load_chatwoot_conversation_history(conversation_id, limit=12)
        plan = plan_live_stock_next_action(intake, {})
    except Exception as exc:
        return {"success": False, "status": "sam_conversation_read_failed", "summary": f"I could not verify conversation {conversation_id}: {exc.__class__.__name__}."}, 503
    messages = history.get("messages") if isinstance(history, dict) else history if isinstance(history, list) else []
    goal = plan.get("goal") or "not established"
    summary = f"SAM conversation {conversation_id}: goal {goal}; stage {plan.get('stage')}; next action {plan.get('next_action')}; {len(messages or [])} recent message(s) inspected."
    if plan.get("missing_fields"):
        summary += " Missing: " + ", ".join(plan["missing_fields"]) + "."
    return {"success": True, "status": "sam_conversation_ready", "summary": summary, "conversation_id": conversation_id, "intake": intake, "conversation_plan": plan, "recent_messages": messages}, 200


def _beacon_status(_args):
    result = beacon_workforce_scorecard(limit=500)
    card = result.get("scorecard") or {}
    summary = (f"Beacon: {card.get('progress_percent', 0)}% readiness, {card.get('approved_assets', 0)} approved asset(s), "
               f"{card.get('production_posts_sent', 0)} published post(s), {card.get('media_review_backlog', 0)} awaiting media review.")
    return {"success": bool(result.get("success")), "status": "beacon_status_ready", "summary": summary, "scorecard": card}, 200 if result.get("success") else 503


def _orders_status(_args):
    try:
        orders = list_orders()
    except Exception as exc:
        return {"success": False, "status": "orders_status_failed", "summary": f"Orders could not be read: {exc.__class__.__name__}."}, 503
    active = [row for row in orders if str(row.get("order_status") or "").lower() not in {"completed", "cancelled", "rejected"}]
    ready = [row for row in orders if str(row.get("approval_status") or "").lower() in {"approved", "quote_ready"}]
    return {"success": True, "status": "orders_status_ready", "summary": f"Orders: {len(orders)} total, {len(active)} active, {len(ready)} approved or quote-ready.", "counts": {"total": len(orders), "active": len(active), "ready": len(ready)}, "orders": orders[:10]}, 200


def _order(args):
    order_id = str(args.get("order_id") or "").strip().upper()
    if not order_id:
        return {"success": False, "status": "order_id_required", "summary": "Tell me which order you want inspected."}, 400
    try:
        detail = get_order_detail(order_id)
        operator = get_order_operator_summary(order_id) or {}
    except Exception as exc:
        return {"success": False, "status": "order_read_failed", "summary": f"I could not verify order {order_id}: {exc.__class__.__name__}."}, 503
    if not detail:
        return {"success": False, "status": "order_not_found", "summary": f"I could not find order {order_id}."}, 404
    order = detail.get("order") if isinstance(detail, dict) and isinstance(detail.get("order"), dict) else detail
    lines = detail.get("lines") if isinstance(detail, dict) else []
    status = order.get("Order_Status") or order.get("order_status") or order.get("status") or "unknown"
    approval = order.get("Approval_Status") or order.get("approval_status") or "not set"
    summary = f"Order {order_id} is {status}; approval {approval}; {len(lines or [])} line(s)."
    actions = operator.get("outstanding_actions") if isinstance(operator, dict) else []
    if actions:
        labels = [str(item.get("label") or item.get("code") or "") if isinstance(item, dict) else str(item) for item in actions[:4]]
        summary += " Next: " + "; ".join(item for item in labels if item) + "."
    return {"success": True, "status": "order_ready", "summary": summary, "order_id": order_id, "detail": detail, "operator_summary": operator}, 200


def _order_pack(args):
    order_id = str(args.get("order_id") or "").strip().upper()
    if not order_id:
        return {"success": False, "status": "order_id_required", "summary": "Tell me which order needs the document pack."}, 400
    try:
        result = prepare_live_stock_sales_pack(order_id, {"created_by": "CHARLIE private executive"})
    except (ValueError, RuntimeError) as exc:
        return {"success": False, "status": "order_pack_preparation_failed", "summary": str(exc)}, 409
    success = result.get("success") is True
    summary = f"Prepared and verified the livestock sales pack for {order_id}. Nothing was sent or reserved." if success else f"The sales pack for {order_id} still needs input: {', '.join(result.get('missing_fields') or [row.get('reason','') for row in result.get('errors') or []])}."
    return {**result, "success": success, "summary": summary, "prepared_only": True}, 200 if success else 409


def _beacon_draft(args):
    result, status = build_beacon_caption_suggestions({"brief": args.get("brief"), "campaign_lane": args.get("campaign_lane")})
    suggestions = result.get("suggestions") or []
    summary = "Beacon prepared three owner-review caption options. Nothing was posted.\n" + "\n\n".join(f"Option {index + 1}: {value}" for index, value in enumerate(suggestions)) if status < 400 else "Beacon could not prepare a safe draft: " + str(result.get("status") or "unknown reason")
    return {**result, "summary": summary, "prepared_only": True, "posts_publicly": False}, status


def _trust(_args):
    result, status = list_capability_trust(limit=50)
    rows = result.get("capabilities") or []
    delegated = [row for row in rows if row.get("tier") in {"delegated", "auto"}]
    summary = f"CHARLIE capability trust: {len(rows)} measured capabilities; {len(delegated)} delegated or auto. Trust is capability-specific and never overrides red-zone approval."
    return {"success": status < 400, "status": "trust_ready", "summary": summary, "capabilities": rows}, status


def _farm_status(args, runtime_context=None):
    context = runtime_context if isinstance(runtime_context, dict) else {}
    question = str(args.get("owner_question") or context.get("owner_question") or "Give me the current farm and herd position.")
    lower = question.lower()
    precise_herd_question = any(token in lower for token in ("how many pig", "pig ", "herd", "litter", "sow", "boar", "weaner", "grower", "breeding", "weight", "pen"))
    agent_id = "herdmaster" if precise_herd_question else "oom-sakkie"
    return delegate_to_agent(
        agent_id,
        {"goal": question, "question": question, "capability": "herd_overview" if agent_id == "herdmaster" else "farm_operating_brief", "subject": context.get("subject") or {}, "required_freshness": "live"},
        intent_id=context.get("intent_id") or "", recorder=context.get("recorder"), event_sink=context.get("event_sink"),
    )


def _pig(args, runtime_context=None):
    pig_id = str(args.get("pig_id") or "").strip().upper()
    if not pig_id:
        return {"success": False, "status": "pig_id_required", "summary": "Tell me the pig ID or tag number you want inspected."}, 400
    context = runtime_context if isinstance(runtime_context, dict) else {}
    return delegate_to_agent(
        "herdmaster",
        {"goal": f"Inspect pig {pig_id}", "question": str(context.get("owner_question") or f"Tell me about pig {pig_id}"), "capability": "pig_profile", "subject": {"type": "pig", "pig_id": pig_id}},
        intent_id=context.get("intent_id") or "", recorder=context.get("recorder"), event_sink=context.get("event_sink"),
    )


def _business_status(_args):
    sections = {}
    for name, reader in (("core", _core_status), ("sam", _sam_status), ("beacon", _beacon_status), ("orders", _orders_status), ("farm", _farm_status)):
        sections[name], _ = reader({})
    summary = "Business status\n" + "\n".join(f"{name.upper()}: {value.get('summary')}" for name, value in sections.items())
    return {"success": all(value.get("success") for value in sections.values()), "status": "business_status_ready", "summary": summary, "sections": sections}, 200


def _create_mission(args, runtime_context=None):
    title = str(args.get("title") or args.get("raw_text") or "").strip()
    if not title:
        return {"success": False, "status": "mission_text_required", "summary": "Tell me what outcome the mission must deliver."}, 400
    raw_text = str(args.get("raw_text") or title).strip()
    approved_mission_id = str(args.get("mission_id") or "").strip()
    if approved_mission_id:
        identity_error = _approved_mission_identity_error(
            approved_mission_id, title, raw_text, runtime_context)
        if identity_error:
            return {"success": False, "status": identity_error,
                "summary": "CORE rejected the explicit mission identity without creating or aliasing a mission."}, 409
        admission, admission_error = _bootstrap_portfolio_admission(
            args.get("portfolio_admission"), approved_mission_id)
        if admission_error:
            return {"success": False, "status": admission_error,
                "summary": "CORE rejected the bootstrap portfolio admission without creating a mission."}, 409
        loaded, loaded_status = get_mission(approved_mission_id)
        if loaded_status < 400:
            mission = loaded.get("mission") or {}
            if (mission.get("mission_id") != approved_mission_id
                    or str(mission.get("title") or "").strip() != title
                    or str(mission.get("raw_text") or "").strip() != raw_text
                    or (admission and not _portfolio_admission_matches(
                        mission.get("metadata"), admission, mission.get("status")))):
                return {"success": False, "status": "mission_identity_replay_conflict",
                    "summary": "CORE found the opaque mission identity with different canonical content."}, 409
            return {"success": True, "status": "existing_mission_reused",
                "summary": f"CORE already has the exact approved mission [{approved_mission_id}].",
                "mission_id": approved_mission_id, "verified": True,
                "duplicate_prevented": True,
                **({"portfolio_admission": admission} if admission else {})}, 200
        if loaded_status != 404:
            return {"success": False, "status": "mission_identity_readback_unavailable",
                "summary": "CORE could not safely establish whether the approved mission identity already exists."}, loaded_status

        existing, existing_status = list_missions(limit=1000, compact=True)
        if existing_status >= 400:
            return {"success": False, "status": "mission_duplicate_readback_unavailable",
                "summary": "CORE could not safely exclude a conflicting mission before creation."}, existing_status
        fingerprint = _mission_fingerprint(title)
        title_collision = next((row for row in existing.get("missions") or []
            if row.get("status") not in {"done", "merged", "deployed", "rejected"}
            and _mission_fingerprint(row.get("title")) == fingerprint
            and row.get("mission_id") != approved_mission_id), None)
        if title_collision:
            return {"success": False, "status": "mission_title_identity_conflict",
                "summary": "CORE found this active title under a different canonical mission identity."}, 409
        metadata = {"created_from": "charlie_private_executive",
            "owner_work": True, "executive_outcome": title[:500],
            "opaque_identity_owner_approved": True}
        if admission:
            metadata["portfolio_admission"] = admission
        result, status = record_mission({
            "mission_id": approved_mission_id,
            "status": "paused" if admission else "new",
            "title": title[:180],
            "raw_text": raw_text[:6000],
            "urgency": str(args.get("urgency") or "P2"),
            "mission_type": str(args.get("mission_type") or "feature build"),
            "approval_level": "LEVEL 3",
            "metadata": metadata,
        }, source_context={"source": "charlie_private_executive"}, exact_identity=True)
        if status < 400 and result.get("mission_id") != approved_mission_id:
            return {"success": False, "status": "mission_identity_alias_rejected",
                "summary": "CORE refused a creation result under a different mission identity."}, 409
        mission_id = result.get("mission_id")
        verified = False
        if status < 400 and mission_id:
            verified_result, verified_status = get_mission(approved_mission_id)
            verified_mission = verified_result.get("mission") or {}
            verified = (verified_status < 400
                and verified_mission.get("mission_id") == approved_mission_id
                and str(verified_mission.get("title") or "").strip() == title
                and str(verified_mission.get("raw_text") or "").strip() == raw_text
                and (not admission or _portfolio_admission_matches(
                    verified_mission.get("metadata"), admission,
                    verified_mission.get("status"))))
        code = status if status >= 400 else (200 if verified else 503)
        return {"success": verified,
            "status": "mission_created_verified" if verified else result.get("status") or "mission_create_unverified",
            "summary": (f"Mission created and verified in CORE: {title} [{approved_mission_id}]. "
                + ("Its bootstrap admission is non-runnable." if admission else "It is waiting in New for approval.")
                if verified else "CORE did not verify the exact approved mission identity and content."),
            "mission_id": mission_id, "verified": verified,
            **({"portfolio_admission": admission} if admission else {})}, code

    existing, existing_status = list_missions(limit=100, compact=True)
    if existing_status < 400:
        fingerprint = _mission_fingerprint(title)
        duplicate = next((row for row in existing.get("missions") or [] if row.get("status") not in {"done", "merged", "deployed", "rejected"} and _mission_fingerprint(row.get("title")) == fingerprint), None)
        if duplicate:
            mission_id = duplicate.get("mission_id")
            return {"success": True, "status": "existing_mission_reused", "summary": f"CORE already has this active outcome [{mission_id}]. I reused it instead of creating a duplicate.", "mission_id": mission_id, "verified": True, "duplicate_prevented": True}, 200
    result, status = record_mission({"title": title[:180], "raw_text": raw_text[:6000], "urgency": str(args.get("urgency") or "P2"), "mission_type": str(args.get("mission_type") or "feature build"), "approval_level": "LEVEL 3", "metadata": {"created_from": "charlie_private_executive", "owner_work": True, "executive_outcome": title[:500]}}, source_context={"source": "charlie_private_executive"})
    mission_id = result.get("mission_id")
    verified = False
    if status < 400 and mission_id:
        loaded, loaded_status = get_mission(mission_id)
        verified = loaded_status < 400 and (loaded.get("mission") or {}).get("mission_id") == mission_id
    code = status if status >= 400 else (200 if verified else 503)
    return {"success": verified, "status": "mission_created_verified" if verified else result.get("status") or "mission_create_unverified", "summary": f"Mission created and verified in CORE: {title} [{mission_id}]. It is waiting in New for approval." if verified else "CORE did not provide enough evidence to verify the mission creation.", "mission_id": mission_id, "verified": verified}, code


def _mission_fingerprint(value):
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").lower()))


def _bootstrap_portfolio_admission(value, mission_id):
    if value in (None, ""):
        return (None, "portfolio_admission_required"
            if mission_id == "CMQ-20260813-05" else "")
    if not isinstance(value, dict):
        return None, "portfolio_admission_mapping_required"
    expected = BOOTSTRAP_PORTFOLIO_ADMISSION
    if mission_id != BOOTSTRAP_PORTFOLIO_MISSION_ID or value != expected:
        return None, "portfolio_admission_not_authorized"
    return dict(expected), ""


def _portfolio_admission_matches(metadata, expected, status):
    metadata = metadata if isinstance(metadata, dict) else {}
    return status == "paused" and metadata.get("portfolio_admission") == expected


def _approved_mission_identity_error(mission_id, title, raw_text, runtime_context):
    if not is_authenticated_private_action_context(runtime_context):
        return "explicit_mission_identity_authentication_required"
    if runtime_context.authentication_scope != "core_private_owner":
        return "explicit_mission_identity_authentication_required"
    if runtime_context.existing_mission_id != mission_id:
        return "explicit_mission_identity_binding_conflict"
    if len(mission_id) > 90 or len(title) > 160 or len(raw_text) > 3000:
        return "explicit_mission_identity_content_invalid"
    if has_malformed_mission_id(mission_id):
        return "explicit_mission_identity_malformed"
    identities = extract_mission_ids(mission_id)
    if identities != [mission_id]:
        return "explicit_mission_identity_malformed"
    referenced = extract_mission_ids(f"{title}\n{raw_text}")
    if any(value != mission_id for value in referenced):
        return "explicit_mission_identity_content_conflict"
    return ""


def _mission_transition(args, target):
    mission_id = args.get("mission_id")
    loaded, status = get_mission(mission_id)
    if status >= 400:
        return {"success": False, "status": "mission_not_found", "summary": "I could not find that mission."}, status
    current = (loaded.get("mission") or {}).get("status")
    allowed = {"approved": {"new", "blocked"}, "paused": {"new", "approved", "blocked"}, "rejected": {"new", "blocked"}}
    if current not in allowed[target]:
        return {"success": False, "status": "transition_not_allowed", "summary": f"I did not change it because {current} cannot safely move to {target}."}, 409
    result, code = update_mission_status(mission_id, target, owner_decision=f"Explicit private CHARLIE owner instruction: {target}", expected_status=current)
    verified = False
    if code < 400:
        reloaded, reload_status = get_mission(mission_id)
        verified = reload_status < 400 and (reloaded.get("mission") or {}).get("status") == target
    final_code = code if code >= 400 else (200 if verified else 503)
    return {"success": verified, "status": f"mission_{target}_verified" if verified else result.get("status") or "mission_transition_unverified", "summary": f"Mission {mission_id} moved from {current} to {target}, and I verified the new state." if verified else "The mission action could not be verified against current Supabase state.", "mission_id": mission_id, "verified": verified}, final_code


def _approve_mission(args): return _mission_transition(args, "approved")
def _pause_mission(args): return _mission_transition(args, "paused")
def _reject_mission(args): return _mission_transition(args, "rejected")


def _send_back_mission(args):
    mission_id = args.get("mission_id")
    loaded, status = get_mission(mission_id)
    if status >= 400:
        return {"success": False, "status": "mission_not_found", "summary": "I could not find that mission."}, status
    mission = loaded.get("mission") or {}
    current = mission.get("status")
    if current not in {"blocked", "pr_ready"}:
        return {"success": False, "status": "transition_not_allowed", "summary": f"I did not change it because {current} is not awaiting review."}, 409
    packet = dict(((mission.get("metadata") or {}).get("review_packet") or {}))
    stage = str(args.get("target_stage") or packet.get("responsible_stage") or packet.get("return_to_stage") or packet.get("blocked_agent") or "builder")
    packet.update({
        "review_status": "send_back",
        "return_to_stage": stage,
        "responsible_stage": stage,
        "owner_decision": "send_back",
        "owner_comments": str(args.get("comments") or "Returned by Charl through private CHARLIE.")[:1000],
    })
    result, code = transition_mission_review_state(
        mission_id, "blocked", packet, expected_status=current,
        owner_decision="Explicit private CHARLIE owner instruction: send back",
        notes=f"Owner returned mission to {stage} through private CHARLIE.",
    )
    verified = False
    if code < 400:
        reloaded, reload_status = get_mission(mission_id)
        updated = reloaded.get("mission") or {}
        updated_packet = ((updated.get("metadata") or {}).get("review_packet") or {})
        verified = reload_status < 400 and updated.get("status") == "blocked" and updated_packet.get("return_to_stage") == stage
    final_code = code if code >= 400 else (200 if verified else 503)
    return {
        "success": verified,
        "status": "mission_send_back_verified" if verified else result.get("status") or "mission_send_back_unverified",
        "summary": f"Mission {mission_id} was returned to {stage}, and I verified the recovery state." if verified else "The send-back could not be verified against current Supabase state.",
        "mission_id": mission_id,
        "target_stage": stage,
        "verified": verified,
    }, final_code






def _ceo_read_settings(cursor):
    cursor.execute("""select pg_backend_pid(),current_setting('transaction_read_only'),current_setting('transaction_isolation'),
        extract(epoch from current_setting('statement_timeout')::interval)*1000,
        extract(epoch from current_setting('lock_timeout')::interval)*1000,
        extract(epoch from current_setting('idle_in_transaction_session_timeout')::interval)*1000""")
    row = cursor.fetchone()
    if (not isinstance(row, (tuple, list)) or len(row) != 6 or type(row[0]) is not int or row[0] < 1
            or list(row[1:3]) != ["on", "repeatable read"]
            or any(type(value) is bool or not 0 < float(value) <= maximum for value, maximum in zip(row[3:], (3000, 1000, 10000)))):
        raise ValueError("ceo_read_actual_bounds_required")
    return (row[0], row[1], row[2], *(float(value) for value in row[3:]))


def _execute_ceo_bounded_read(intent_type, args, context):
    """One fixed read on the existing strict utility; caller owns its deadline and disposal."""
    from contextlib import contextmanager
    from threading import Event, Timer
    import math
    import json
    import hashlib
    from modules.charlie.private_executive import build_schedulable_read
    lease, guard = context.get("ceo_worker_lease"), context.get("ceo_read_guard")
    db = context.get("ceo_read_db")
    scope = context.get("ceo_read_scope")
    if (context.get("model_calls_forbidden") is not True or not isinstance(lease, dict)
            or lease.get("binding_id") != context.get("binding_id") or not lease.get("lease_id")
            or context.get("ceo_read_capability") != intent_type
            or not callable(guard) or not callable(getattr(guard, "remaining_seconds", None))
            or not isinstance(db, dict) or set(db) - {"database_url", "connect_factory"}
            or not isinstance(scope, dict)
            or not isinstance(context.get("ceo_read_command_id"), str)
            or not isinstance(context.get("ceo_read_subject_sha256"), str)):
        return {"success": False, "status": "ceo_read_current_scope_required"}, 403
    try:
        descriptor = build_schedulable_read(context.get("owner_question") or "Read the exact retained source",
            {"type": intent_type, "args": args, "risk_flags": []},
            {"open_context": {"active_subject": context.get("subject") or {}}}, binding_id=context["binding_id"])
        scope_hash = hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        if (descriptor["resource_id"] != context.get("ceo_read_resource") or scope_hash != lease.get("policy_scope_sha256")
                or intent_type not in scope.get("allowed_capabilities", []) or descriptor["resource_id"] not in scope.get("allowed_resource_ids", [])):
            raise ValueError("ceo_read_resource_changed")
        if intent_type == "read_business_status":
            for child in ("read_core_status", "read_sam_status", "read_beacon_status", "read_orders_status", "read_farm_status"):
                required = build_schedulable_read("Read the approved canonical source", {"type": child, "args": {}, "risk_flags": []}, {}, binding_id=context["binding_id"])
                if child not in scope.get("allowed_capabilities", []) or required["resource_id"] not in scope.get("allowed_resource_ids", []):
                    raise ValueError("ceo_business_domain_scope_unavailable")
        remaining = guard.remaining_seconds()
        if type(remaining) not in (int, float) or not math.isfinite(remaining) or remaining < 12 or guard() is not True:
            raise ValueError("ceo_read_guard_denied")
        seconds = min(20.0, max(1.0, guard.remaining_seconds() - 10.0))
    except (ValueError, KeyError, TypeError):
        return {"success": False, "status": "ceo_read_scope_or_freshness_not_qualified"}, 403
    expired = Event()
    holder = {"connection": None, "overflow": False}
    def cancel():
        expired.set()
        connection = holder["connection"]
        if connection is not None:
            try:
                connection.cancel_safe(timeout=1)
            except Exception:
                pass
            finally:
                connection.close()
    timer = Timer(seconds, cancel)
    timer.daemon = True
    timer.start()  # Covers acquisition/bootstrap too; that utility retains its own3s limits.
    result, status, failure, before = None, 503, None, None
    try:
        from modules.charlie.email_store import transaction
        from modules.charlie.mission_store import _connect as canonical_connect
        from modules.oom_sakkie.bounded_postgres_read import connect_bounded_postgres
        import psycopg
        def acquire_exact(approved_uri):
            # Keep the canonical native acquisition unchanged, including stricter
            # role/default settings; the existing utility contributes wall time.
            def native(target, **_unused_startup_options):
                return canonical_connect(target, db.get("connect_factory"))
            value = connect_bounded_postgres(database_url=approved_uri, connect=native,
                connect_deadline_seconds=3)
            if type(value) is not psycopg.Connection:
                value.close()
                raise ValueError("ceo_read_acquisition_context_unqualified")
            return value
        with transaction(database_url=db.get("database_url"), connect_factory=acquire_exact,
                         read_only=True, repeatable_read=True) as cursor:
            connection = cursor.connection
            holder["connection"] = connection
            if expired.is_set() or guard() is not True:
                raise TimeoutError("ceo_read_owned_deadline_expired")
            before = _ceo_read_settings(cursor)
            counter = [0]
            def active():
                return (not expired.is_set() and not holder["overflow"] and not connection.closed and guard() is True)
            @contextmanager
            def borrowed(_unused):
                if not active():
                    raise ValueError("ceo_read_borrowed_scope_lost")
                yield connection  # Never enter/finalize the parent connection.
            def cursor_name():
                counter[0] += 1
                return "ceo_read_" + str(before[0]) + "_" + str(counter[0])
            borrowed.transaction_managed = True
            borrowed.ceo_managed_read = True
            borrowed.owned_connection = connection
            borrowed.nonfinalizing = True
            borrowed.ceo_max_rows = 1000
            borrowed.ceo_cursor_name = cursor_name
            borrowed.ceo_overflow = lambda: holder.update(overflow=True)
            borrowed.ceo_overflowed = lambda: holder["overflow"]
            target = {"host": connection.info.host, "dbname": connection.info.dbname,
                "port": connection.info.port, "user": connection.info.user}
            managed = {"connection": connection, "cursor": cursor, "backend_pid": before[0],
                "target": target, "effective_caps_ms": before[3:], "guard": active}
            result, status = _ceo_canonical_read(intent_type, args, context, cursor, borrowed, managed)
            if holder["overflow"]:
                raise ValueError("ceo_read_row_scope_exceeded")
            if expired.is_set() or guard() is not True:
                raise TimeoutError("ceo_read_owned_deadline_expired")
            if (not isinstance(result, dict) or status >= 400 or result.get("success") is not True
                    or result.get("reconciliation_required") is True):
                raise ValueError("ceo_read_canonical_source_unavailable")
            after = _ceo_read_settings(cursor)
            if before[:3] != after[:3] or any(value > original for value, original in zip(after[3:], before[3:])):
                raise ValueError("ceo_read_effective_bounds_changed")
    except Exception as exc:
        failure = exc
    finally:
        timer.cancel()
        timer.join(timeout=2)
        connection = holder["connection"]
        try:
            if connection is not None and not connection.closed:
                connection.close()
            if connection is not None and not connection.closed:
                raise RuntimeError("ceo_read_connection_cleanup_unproven")
        except Exception as exc:
            failure = exc
        if timer.is_alive():
            failure = RuntimeError("ceo_read_cleanup_uncertain")
    if failure is not None or expired.is_set():
        known_coverage_hold = (isinstance(failure, ValueError) and str(failure) == "ceo_read_row_scope_exceeded"
            and not expired.is_set() and not timer.is_alive())
        return {"success": False, "status": "ceo_read_coverage_held" if known_coverage_hold else "ceo_read_transport_unknown",
            "summary": "The declared source scope exceeds this bounded read." if known_coverage_hold else "I could not verify this source safely in the current bounded cycle.",
            "coverage_complete": False, "reconciliation_required": not known_coverage_hold,
            "retry_permitted": False, "error_type": type(failure).__name__ if failure else "TimeoutError",
            "acquisition_custody": "existing_bounded_utility_owns_late_connections", "acquisition_worker_reaped": None}, 409 if known_coverage_hold else 503
    return {**result, "model_calls": 0, "ceo_read_transport": {"readonly": True, "isolation": "repeatable read",
        "backend_pid": before[0], "effective_caps_ms": list(before[3:]), "owned_deadline_seconds": seconds,
        "connection_closed": True, "timer_joined": True, "acquisition_custody": "existing_bounded_utility",
        "acquisition_worker_reaped": None, "native_verified_by_this_result": False}}, status


def _ceo_canonical_read(intent, args, context, cursor, borrowed, managed):
    """Closed existing-source dispatch. No model, Sheets, local runner or provider history."""
    options = {"database_url": "ceo-existing-owned-read", "connect_factory": borrowed}
    if intent == "read_email_admin":
        from modules.charlie.email_store import email_brief
        value = email_brief(context["binding_id"], transaction_managed=True, managed_scope=managed, **options)
        return value, 200 if value.get("success") else 503
    if intent == "read_admin_work_items":
        value, code = list_work_items(context["binding_id"], include_closed=args.get("include_closed", False),
            read_bounded=True, transaction_managed=True, managed_scope=managed, **options)
        return value, code
    if intent == "read_admin_work_item":
        return get_work_item(context["binding_id"], args["work_item_id"], read_bounded=True,
            transaction_managed=True, managed_scope=managed, **options)
    if intent == "read_mission":
        value, code = get_mission(args["mission_id"], **options)
        mission = value.get("mission") or {}
        return {**value, "summary": str(mission.get("title") or args["mission_id"]) + ": " + str(mission.get("status") or "unavailable")}, code
    if intent in {"read_queue", "read_blocked"}:
        value, code = list_missions(status="blocked" if intent == "read_blocked" else "owner_queue", limit=20, compact=False, **options)
        return {**value, "summary": "Canonical " + ("blocked work" if intent == "read_blocked" else "owner queue") + ": " + str(len(value.get("missions") or [])) + " retained mission(s)."}, code
    if intent in {"read_core_status", "read_workforce"}:
        value, code = mission_status_summary(**options)
        counts = value.get("counts") or {}
        return {**value, "summary": "CORE canonical state: " + ", ".join(str(key) + " " + str(number) for key, number in sorted(counts.items())) + ". Local runner heartbeat is not observed from this hosted read.",
            "runner_observed": False}, code
    if intent == "read_analyst":
        value, code = analyst_scorecard(limit=25, **options)
        card = value.get("scorecard") or {}
        complete = card.get("observation_source_status") == "ok"
        return {**value, "success": value.get("success") is True and complete,
            "summary": "ANALYST recent canonical proposals: " + str(card.get("proposals_total", 0)) + "; observation coverage " + str(card.get("observation_source_status", "unknown")) + "."}, code if complete else 503
    if intent == "read_decisions":
        value, code = list_owner_approval_inbox(limit_per_status=10, **options)
        sources = value.get("source_statuses") or {}
        complete = value.get("configured") is True and bool(sources) and all(type(status) is int and status < 400 for status in sources.values())
        return {**value, "success": value.get("success") is True and complete,
            "summary": "Owner decisions: " + str(value.get("pending_count", 0)) + " in the verified retained source scope." if complete else "Owner-decision source coverage is incomplete; no clear-work claim is made."}, code if complete else 503
    if intent == "read_trust":
        value, code = list_capability_trust(limit=100, **options)
        return {**value, "summary": "Canonical capability trust: " + str(len(value.get("capabilities") or [])) + " retained capability record(s)."}, code
    if intent == "read_sam_status":
        value, code = live_stock_learning_scorecard(limit=500, **options)
        return {**value, "summary": "SAM canonical learning review (latest bounded event window).", "coverage_window": "latest500_retained_events"}, code
    if intent == "read_beacon_status":
        value = beacon_workforce_scorecard(limit=100, **options)
        code = 200 if value.get("success") is True else 503
        return {**value, "summary": "Beacon canonical readiness: " + str((value.get("scorecard") or {}).get("progress_percent", 0)) + "% across the bounded retained evidence window."}, code
    if intent in {"read_orders_status", "read_order"}:
        from modules.orders import order_supabase_read
        if intent == "read_orders_status":
            rows = order_supabase_read.list_orders(connect_factory=borrowed)
            return {"success": True, "status": "canonical_orders_ready", "orders": rows,
                "summary": "Orders: " + str(len(rows)) + " canonical order(s); no order action taken."}, 200
        detail = order_supabase_read.get_order_detail(args["order_id"], connect_factory=borrowed)
        if not detail:
            return {"success": False, "status": "order_not_found"}, 404
        return {"success": True, "status": "canonical_order_ready", "order_id": args["order_id"], "detail": detail,
            "summary": "Order " + args["order_id"] + ": " + str((detail.get("order") or {}).get("order_status") or "state unavailable") + "; no order action taken."}, 200
    if intent in {"read_farm_status", "read_pig"}:
        from modules.pig_weights import farm_supabase_read_service
        if intent == "read_pig":
            detail = farm_supabase_read_service.get_pig_detail(args["pig_id"], connect_factory=borrowed)
            return {"success": bool(detail), "status": "canonical_pig_ready" if detail else "pig_not_found", "detail": detail,
                "summary": "Pig " + args["pig_id"] + ": " + ("canonical profile verified; no farm action taken." if detail else "no matching retained canonical profile.")}, 200 if detail else 404
        from modules.pig_weights.pig_weights_service import get_pig_allocation_readiness
        inputs = farm_supabase_read_service._get_allocation_input_rows_queries(connect_factory=borrowed)
        if getattr(borrowed, "ceo_overflowed", lambda: False)():
            raise ValueError("ceo_read_row_scope_exceeded")
        readiness = get_pig_allocation_readiness(canonical_inputs=inputs, allow_sheet_fallback=False)
        return {"success": readiness.get("success") is True, "status": "canonical_farm_read_ready", "readiness": readiness,
            "summary": "Farm canonical allocation review: " + str((readiness.get("summary") or {}).get("total", 0)) + " pig(s); no farm or sale action taken."}, 200 if readiness.get("success") is True else 503
    if intent == "read_sam_conversation":
        cursor.execute("""select review_event_id,chatwoot_conversation_id,chatwoot_message_id,
            customer_message_excerpt,sam_reply_excerpt,recommended_action,created_at
            from public.current_actionable_sam_live_stock_review_events
            where chatwoot_conversation_id::text=%(conversation)s
              and exists(select 1 from public.charlie_owner_bindings b where b.binding_id=%(binding)s and b.status='active')
            order by created_at desc,review_event_id desc limit 13""",
            {"conversation": args["conversation_id"], "binding": context["binding_id"]})
        rows = cursor.fetchall()
        if (len(rows) > 13 or any(not isinstance(row, (tuple, list)) or len(row) != 7
                or str(row[1]) != args["conversation_id"] for row in rows)):
            raise ValueError("ceo_retained_conversation_scope_mismatch")
        more = len(rows) > 12
        rows = rows[:12]
        observed = max((row[6] for row in rows if row[6] is not None), default=None)
        return {"success": True, "status": "sam_retained_conversation_observations", "conversation_id": args["conversation_id"],
            "source": "canonical_actionable_review_events", "provider_freshness": "UNOBSERVED", "coverage_complete": False,
            "as_of": observed.isoformat() if hasattr(observed, "isoformat") else str(observed) if observed else None,
            "more_retained_rows": more, "events": [{"event_id": row[0], "conversation_id": str(row[1]), "provider_message_id": str(row[2]),
                "customer_excerpt": row[3], "sam_excerpt": row[4], "next_action": row[5], "observed_at": row[6].isoformat() if hasattr(row[6], "isoformat") else str(row[6])} for row in rows],
            "summary": "SAM conversation " + args["conversation_id"] + ": " + str(len(rows)) + " retained canonical review observation(s), as of " + (observed.isoformat() if hasattr(observed, "isoformat") else str(observed) if observed else "unobserved") + ". Provider freshness is unverified; this is incomplete retained coverage, not a refreshed Chatwoot history."}, 200
    if intent == "read_business_status":
        sections = {}
        for name, child in (("core", "read_core_status"), ("sam", "read_sam_status"), ("beacon", "read_beacon_status"), ("orders", "read_orders_status"), ("farm", "read_farm_status")):
            sections[name], code = _ceo_canonical_read(child, {}, context, cursor, borrowed, managed)
            if code >= 400 or sections[name].get("success") is not True:
                return {"success": False, "status": "business_source_coverage_incomplete", "summary": "A required canonical business source could not be verified."}, 503
        return {"success": True, "status": "business_canonical_reads_ready", "sections": sections,
            "summary": "Business canonical sources\n" + "\n".join(name.upper() + ": " + str(value.get("summary") or "unavailable") for name, value in sections.items())}, 200
    return {"success": False, "status": "ceo_read_capability_not_closed"}, 403
