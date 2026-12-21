"""Evidence-grounded multi-tool executive loop for private CHARLIE."""

from __future__ import annotations

from modules.oom_sakkie.model_budget import budgeted_urlopen

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import hashlib
import re
import urllib.request

from modules.charlie.private_policy import authority_for_intent
from modules.charlie.private_policy import private_policy
from modules.charlie.private_capabilities import capability_metadata, follow_up_capabilities, select_capabilities
from modules.charlie.private_tools import TOOL_FOR_INTENT, execute_private_tool

MAX_TOOLS_PER_TURN = 8
MAX_INITIAL_TOOLS = 5

READ_PLANS = {
    "read_core_status": ("read_core_status", "read_blocked"),
    "executive_brief": ("read_core_status", "read_blocked", "read_decisions", "read_analyst"),
    "read_business_status": ("read_business_status",),
    "read_queue": ("read_queue",),
    "read_blocked": ("read_blocked",),
    "read_mission": ("read_mission",),
    "read_workforce": ("read_workforce",),
    "read_analyst": ("read_analyst",),
    "read_decisions": ("read_decisions",),
    "read_sam_status": ("read_sam_status",),
    "read_beacon_status": ("read_beacon_status",),
    "read_orders_status": ("read_orders_status",),
    "read_farm_status": ("read_farm_status",),
    "read_order": ("read_order",),
    "prepare_order_pack": ("prepare_order_pack",),
    "prepare_beacon_draft": ("prepare_beacon_draft",),
    "read_trust": ("read_trust",),
    "read_sam_conversation": ("read_sam_conversation",),
}


def build_executive_plan(owner_text, intent, context=None, *, exact_read=False):
    context = context if isinstance(context, dict) else {}
    intent_type = str(intent.get("type") or "clarify")
    if exact_read:
        if (not intent_type.startswith("read_") or intent_type not in TOOL_FOR_INTENT
                or intent.get("risk_flags")
                or not authority_for_intent(intent_type, (), explicit_owner_command=False)["allowed"]):
            raise ValueError("scheduled_read_intent_required")
        tools = [intent_type]
    else:
        tools = select_capabilities(owner_text, intent_type, intent.get("args") or {}, limit=MAX_INITIAL_TOOLS)
    if not tools and intent_type != "investigate":
        tools = list(READ_PLANS.get(intent_type) or (intent_type,))[:MAX_INITIAL_TOOLS]
    subject = _subject(intent_type, intent.get("args") or {}, context)
    goal = _goal(owner_text, intent_type, subject)
    if exact_read:
        required = list(capability_metadata(intent_type).get("required_args") or [])
        if intent_type == "read_admin_work_item":
            required.append("work_item_id")
        resolved = _tool_args(intent_type, intent.get("args") or {}, subject)
        if any(not resolved.get(key) for key in required):
            raise ValueError("scheduled_read_exact_target_required")
    return {
        "version": "charlie_private_executive_plan_v3",
        "goal": goal,
        "subject": subject,
        "intent_type": intent_type,
        "exact_read": exact_read,
        "tools": [{"intent_type": item, "args": _tool_args(item, intent.get("args") or {}, subject)} for item in tools],
        "completion_condition": "Return a direct answer supported by authoritative evidence, identify unresolved gaps, and recommend or delegate the next bounded action.",
        "risk_flags": list(intent.get("risk_flags") or []),
        "existing_commitments": list(((context.get("open_context") or {}).get("commitments") or [])),
        "legacy_follow_ups": [dict(item) for item in ((context.get("open_context") or {}).get("pending_follow_ups") or [])],
        "existing_follow_ups": [dict(item) for item in ((context.get("open_context") or {}).get("scheduled_reads_v1") or [])],
        "owner_preferences": dict(context.get("preferences") or {}),
        "recent_conversation": [{"role": row.get("role"), "content": str(row.get("content") or "")[:700]} for row in (context.get("messages") or [])[-6:]],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def run_executive_plan(plan, intent_id, *, recorder=None, event_sink=None, runtime_context=None, guard=None, minimum_remaining_seconds=0):
    evidence = _run_steps((plan.get("tools") or [])[:MAX_INITIAL_TOOLS], plan, intent_id, recorder, event_sink=event_sink, start_index=1, runtime_context=runtime_context, guard=guard, minimum_remaining_seconds=minimum_remaining_seconds)
    selected = [item.get("intent_type") for item in evidence]
    follow_ups = [] if plan.get("exact_read") else follow_up_capabilities(evidence, selected, limit=MAX_TOOLS_PER_TURN - len(evidence))
    if follow_ups:
        steps = [{"intent_type": name, "args": {}} for name in follow_ups]
        evidence.extend(_run_steps(steps, plan, intent_id, recorder, event_sink=event_sink, start_index=len(evidence) + 1, runtime_context=runtime_context, guard=guard, minimum_remaining_seconds=minimum_remaining_seconds))
    return sorted(evidence, key=lambda item: item.get("step") or 0)


def _run_steps(steps, plan, intent_id, recorder, *, event_sink=None, start_index, runtime_context=None, guard=None, minimum_remaining_seconds=0):
    authorized = []
    evidence = []
    for index, step in enumerate(steps, start=start_index):
        if not _executive_guard_allows(guard):
            evidence.append({"step": index, "intent_type": step.get("intent_type"), "success": False, "status": 409, "result": {"status": "executive_guard_denied", "summary": "The current execution fence is unavailable."}})
            break
        intent_type = step.get("intent_type")
        authority = authority_for_intent(intent_type, plan.get("risk_flags"), explicit_owner_command=False)
        if not authority["allowed"]:
            evidence.append({"step": index, "intent_type": intent_type, "success": False, "status": "authority_denied", "authority": authority})
            break
        if event_sink:
            event_sink("capability_started", {"capability": intent_type, "domain": capability_metadata(intent_type).get("domain")})
        authorized.append((index, step, authority))
    with ThreadPoolExecutor(max_workers=max(1, len(authorized))) as pool:
        futures = [(index, step, authority, pool.submit(
            _execute_step, step, plan, intent_id, recorder, event_sink, runtime_context=runtime_context, guard=guard, minimum_remaining_seconds=minimum_remaining_seconds,
        )) for index, step, authority in authorized]
        completed = [(index, step, authority, future.result()) for index, step, authority, future in futures]
    for index, step, authority, (result, status) in completed:
        intent_type = step.get("intent_type")
        succeeded = status < 400 and result.get("success") is not False
        metadata = capability_metadata(intent_type)
        item = {"step": index, "intent_type": intent_type, "tool": TOOL_FOR_INTENT.get(intent_type, intent_type), "success": succeeded, "status": status, "result": result,
                "domain": metadata.get("domain"), "source_of_truth": metadata.get("source_of_truth"), "freshness_seconds": metadata.get("freshness_seconds"),
                "observed_at": datetime.now(timezone.utc).isoformat()}
        evidence.append(item)
        if event_sink and _executive_guard_allows(guard):
            event_sink("evidence_received", {"capability": intent_type, "domain": item.get("domain"), "success": succeeded, "status": status, "summary": str(result.get("summary") or "")[:240]})
        if recorder and _executive_guard_allows(guard):
            recorder(intent_id, item["tool"], authority["tier"], step.get("args") or {}, result, status="succeeded" if succeeded else "failed")
    return evidence


def _executive_guard_allows(guard):
    if guard is None:
        return True
    try:
        return callable(guard) and guard() is True
    except Exception:
        return False


def _execute_step(step, plan, intent_id, recorder, event_sink, *, runtime_context=None, guard=None, minimum_remaining_seconds=0):
    intent_type = step.get("intent_type")
    args = step.get("args") or {}
    if not _executive_guard_allows(guard):
        return {"success": False, "status": "executive_guard_denied", "summary": "The current execution fence is unavailable."}, 409
    if minimum_remaining_seconds:
        remaining = getattr(guard, "remaining_seconds", None)
        if (type(minimum_remaining_seconds) not in (int, float) or minimum_remaining_seconds < 0
                or not callable(remaining) or remaining() < minimum_remaining_seconds):
            return {"success": False, "status": "executive_read_budget_held", "summary": "The remaining cycle window is too short for this read."}, 409
    if intent_type.startswith("read_"):
        result = execute_private_tool(intent_type, args, {
            **(runtime_context or {}),
            "intent_id": intent_id, "recorder": recorder, "event_sink": event_sink,
            "owner_question": plan.get("goal"), "subject": plan.get("subject") or {},
        })
    else:
        result = execute_private_tool(intent_type, args)
    if not _executive_guard_allows(guard):
        return {"success": False, "status": "executive_guard_lost_after_read", "summary": "The read finished after its execution fence was lost; no current result is claimed."}, 409
    return result


def compose_executive_reply(plan, evidence, *, environ=None, http_open=None, allow_model=True):
    successful = [item for item in evidence if item.get("success")]
    if not successful:
        if plan.get("intent_type") == "investigate" and not evidence:
            return "I understand the question, but I do not yet have an authoritative capability for that domain. I can log a bounded CORE mission to add it rather than guess."
        first = evidence[0] if evidence else {}
        result = first.get("result") if isinstance(first.get("result"), dict) else {}
        return result.get("summary") or "I could not verify that from the authoritative system, so I will not guess."
    primary = successful[0].get("result") or {}
    intent_type = plan.get("intent_type")
    if intent_type not in {"read_core_status", "executive_brief"}:
        lines = [str(primary.get("summary") or "I verified the requested information.")]
        supporting = [str((item.get("result") or {}).get("summary") or "") for item in successful[1:]]
        lines.extend(value for value in supporting if value and value not in lines)
        failed = [item for item in evidence if not item.get("success")]
        if failed:
            lines.append("Evidence gap: " + ", ".join(str(item.get("tool") or item.get("intent_type")) for item in failed) + " could not be verified.")
        deterministic = "\n".join(lines)
        return _grounded_synthesis(plan, evidence, deterministic, environ=environ, http_open=http_open, allow_model=allow_model)
    lines = [str(primary.get("summary") or "CORE status verified.")]
    by_intent = {item.get("intent_type"): item.get("result") or {} for item in successful[1:]}
    blocked = by_intent.get("read_blocked") or {}
    blocked_rows = blocked.get("missions") or []
    genuine = [row for row in blocked_rows if row.get("owner_required")]
    recoverable = [row for row in blocked_rows if not row.get("owner_required")]
    if blocked_rows:
        recoverable_verb = "is" if len(recoverable) == 1 else "are"
        genuine_verb = "genuinely needs" if len(genuine) == 1 else "genuinely need"
        lines.append(f"Of the blocked missions, {len(recoverable)} {recoverable_verb} CORE-recoverable and {len(genuine)} {genuine_verb} your decision.")
        for row in genuine[:3]:
            reason = str(row.get('reason') or 'reason unavailable').rstrip('. ')
            lines.append(f"Your decision: {row.get('title') or row.get('mission_id')} - {reason}."
            )
    decisions = by_intent.get("read_decisions") or {}
    pending = decisions.get("items") or []
    if pending:
        lines.append(f"There are {len(pending)} verified owner decision item(s) waiting.")
    analyst = by_intent.get("read_analyst") or {}
    if analyst.get("summary"):
        lines.append(str(analyst["summary"]))
    deterministic = "\n".join(lines)
    return _grounded_synthesis(plan, evidence, deterministic, environ=environ, http_open=http_open, allow_model=allow_model)


def _grounded_synthesis(plan, evidence, fallback, *, environ=None, http_open=None, allow_model=True):
    if allow_model is not True:
        return fallback
    policy = private_policy(environ)
    if not policy.get("llm_enabled"):
        return fallback
    safe_evidence = []
    for item in evidence:
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        safe_evidence.append({
              "capability": item.get("intent_type"),
              "success": item.get("success"),
              "status": item.get("status"),
              "summary": str(result.get("summary") or "")[:2000],
              "structured_result": _bounded_agent_result(result),
          })
    payload = {
        "model": policy["llm_model"],
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": "You are CHARLIE, Charl's private digital executive. Think across the supplied agent evidence, do not copy tool text. Answer the question directly in the first sentence, then add only useful context, anomalies, business impact, and a practical recommendation. Sound like a calm, capable human executive speaking to Charl. Use plain language and natural paragraphs, not labels such as Verified facts or Inference unless uncertainty truly matters. Distinguish verified facts from inference without exposing JSON, agent internals, capability names, or code. Never invent facts or actions, never request approval for reads, and never claim an action occurred unless evidence proves it."},
            {"role": "user", "content": json.dumps({"goal": plan.get("goal"), "subject": plan.get("subject"), "owner_preferences": plan.get("owner_preferences") or {}, "recent_conversation": plan.get("recent_conversation") or [], "agent_evidence": safe_evidence, "deterministic_fallback": fallback})},
        ],
    }
    source = environ if environ is not None else __import__("os").environ
    request = urllib.request.Request(
        policy["llm_url"], data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {source.get('OPENAI_API_KEY', '')}", "Content-Type": "application/json"}, method="POST",
    )
    try:
        with budgeted_urlopen(request, timeout=30, purpose="charlie_private_answer", environ=source, http_open=http_open) as response:
            parsed = json.loads(response.read().decode("utf-8"))
        text = str(parsed["choices"][0]["message"]["content"] or "").strip()
        return text[:3900] if text else fallback
    except Exception:
        return fallback


def _bounded_agent_result(result):
    if not isinstance(result, dict):
        return {}
    allowed = ("direct_answer", "facts", "metrics", "breakdown", "anomalies", "inferences", "recommendations", "unresolved_questions", "sources", "freshness", "confidence", "agent")
    packet = {key: result.get(key) for key in allowed if result.get(key) not in (None, "", [], {})}
    encoded = json.dumps(packet, default=str)
    if len(encoded) <= 12000:
        return packet
    return {key: packet.get(key) for key in ("direct_answer", "facts", "metrics", "anomalies", "recommendations", "freshness", "confidence", "agent") if key in packet}


def context_after_plan(plan, evidence):
    from modules.charlie.outcome_closure import operational_outcome_closure

    successful = [item for item in evidence if item.get("success")]
    subject = dict(plan.get("subject") or {})
    primary = (successful[0].get("result") or {}) if successful else {}
    active = primary.get("active_missions") or []
    if active:
        subject = {"type": "mission", "mission_id": active[0].get("mission_id"), "title": active[0].get("title")}
    mission = primary.get("mission") if isinstance(primary.get("mission"), dict) else {}
    if mission:
        subject = {"type": "mission", "mission_id": mission.get("mission_id"), "title": mission.get("title")}
    elif primary.get("mission_id"):
        subject = {"type": "mission", "mission_id": primary.get("mission_id")}
    failed = [item for item in evidence if not item.get("success")]
    commitments = [dict(item) for item in (plan.get("existing_commitments") or []) if isinstance(item, dict)]
    for item in successful:
        result = item.get("result") or {}
        if result.get("mission_id"):
            _upsert_commitment(commitments, {
                "type": "core_mission",
                "mission_id": result.get("mission_id"),
                "goal": plan.get("goal"),
                "status": "monitoring",
                "acceptance": plan.get("completion_condition"),
                "next_check": "Read current Supabase mission state before reporting completion.",
            })
        elif result.get("prepared_only"):
            _upsert_commitment(commitments, {
                "type": "prepared_domain_work",
                "goal": plan.get("goal"),
                "status": "awaiting_owner_review",
                "next_check": "Verify the prepared artifact and current source state before execution.",
            })
        mission = result.get("mission") if isinstance(result.get("mission"), dict) else {}
        if mission.get("mission_id") and mission.get("status") in {"done", "merged", "deployed", "rejected"}:
            metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
            if "ceo_delegation" in metadata:
                _upsert_commitment(commitments, {
                    "type": "core_mission", "mission_id": mission["mission_id"], "goal": plan.get("goal"),
                    "status": "delivered_unfinished", "completed_state": mission.get("status"),
                    "next_check": "Await current producer-bound canonical domain-outcome reconciliation.",
                    "business_capability_status": "unverified", "technical_delivery_only": True})
                continue
            closure = operational_outcome_closure(mission)
            _upsert_commitment(commitments, {
                "type": "core_mission", "mission_id": mission.get("mission_id"), "goal": plan.get("goal"),
                "status": "delivered_unfinished" if closure.get("unfinished") else "completed",
                "completed_state": mission.get("status"),
                "business_capability_status": closure.get("business_capability_status"),
                "next_check": closure.get("next_action") if closure.get("unfinished") else "Business outcome verified.",
                "follow_up_mission_id": closure.get("follow_up_mission_id"),
            })
    return {
        "version": "charlie_private_context_v2",
        "goal": plan.get("goal"),
        "stage": "verified" if successful and not failed else "needs_follow_up",
        "active_subject": subject,
        "last_intent": plan.get("intent_type"),
        "last_plan": {"tools": [step.get("intent_type") for step in plan.get("tools") or []], "completion_condition": plan.get("completion_condition")},
        "last_evidence": [{"tool": item.get("tool"), "success": item.get("success"), "status": item.get("status"), "source_of_truth": item.get("source_of_truth"), "observed_at": item.get("observed_at")} for item in evidence],
        "scheduled_reads_v1": [dict(item) for item in (plan.get("existing_follow_ups") or [])],
        "pending_follow_ups": [dict(item) for item in (plan.get("legacy_follow_ups") or [])],
        "evidence_follow_ups": ([{"reason": "authoritative_tool_failed", "tools": [item.get("tool") for item in failed]}] if failed else []),
        "commitments": commitments,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _subject(intent_type, args, context):
    mission_id = str(args.get("mission_id") or "").strip()
    if mission_id:
        return {"type": "mission", "mission_id": mission_id}
    if args.get("work_item_id"):
        return {"type": "admin_work", "work_item_id": args["work_item_id"]}
    if args.get("pig_id"):
        return {"type": "pig", "pig_id": args["pig_id"]}
    if args.get("conversation_id"):
        return {"type": "sam_conversation", "conversation_id": args["conversation_id"]}
    if args.get("order_id"):
        return {"type": "order", "order_id": args.get("order_id")}
    existing = context.get("open_context") if isinstance(context.get("open_context"), dict) else {}
    active = existing.get("active_subject") if isinstance(existing.get("active_subject"), dict) else {}
    if intent_type == "read_mission" and active.get("mission_id"):
        return active
    return {"type": "core" if intent_type in {"read_core_status", "read_queue", "read_blocked", "executive_brief"} else intent_type.removeprefix("read_")}


def _tool_args(intent_type, args, subject):
    if intent_type == "read_mission":
        return {"mission_id": args.get("mission_id") or subject.get("mission_id")}
    return dict(args)


def _goal(owner_text, intent_type, subject):
    if intent_type in {"read_core_status", "executive_brief"}:
        return "Give Charl a verified operational picture of CORE and identify only decisions that genuinely need him."
    if intent_type == "read_mission":
        return f"Explain the current state and next action for mission {subject.get('mission_id') or ''}.".strip()
    return str(owner_text or f"Complete {intent_type}")[:1000]


def _upsert_commitment(commitments, new_item):
    key = (new_item.get("type"), new_item.get("mission_id") or new_item.get("goal"))
    for index, item in enumerate(commitments):
        if (item.get("type"), item.get("mission_id") or item.get("goal")) == key:
            commitments[index] = {**item, **new_item}
            return
    commitments.append(new_item)


# Closed existing read catalogue. A resource name is not an authority grant:
# admission and execution both require exact current canonical policy membership.
CEO_SCHEDULABLE_READ_RESOURCES = {
    "read_email_admin": "gmail_mailbox:charlnieuwendyk@gmail.com",
    "read_admin_work_items": "charlie_owner:{binding_id}",
    "read_admin_work_item": "charlie_owner:{binding_id}",
    "read_core_status": "core_repository:Crewless9086/amadeus-pig-tracking-system",
    "read_queue": "core_repository:Crewless9086/amadeus-pig-tracking-system",
    "read_blocked": "core_repository:Crewless9086/amadeus-pig-tracking-system",
    "read_workforce": "core_repository:Crewless9086/amadeus-pig-tracking-system",
    "read_analyst": "core_repository:Crewless9086/amadeus-pig-tracking-system",
    "read_decisions": "core_repository:Crewless9086/amadeus-pig-tracking-system",
    "read_trust": "core_repository:Crewless9086/amadeus-pig-tracking-system",
    "read_mission": "core_mission:{mission_id}",
    "read_business_status": "business_portfolio:amadeus",
    "read_sam_status": "sam:live_stock",
    "read_beacon_status": "beacon:workforce",
    "read_orders_status": "orders:portfolio",
    "read_farm_status": "farm:amadeus",
    "read_order": "order:{order_id}",
    "read_pig": "pig:{pig_id}",
    "read_sam_conversation": "sam_conversation:{conversation_id}",
}
_CEO_TARGET_ARGS = {
    "read_mission": "mission_id", "read_admin_work_item": "work_item_id",
    "read_order": "order_id", "read_pig": "pig_id",
    "read_sam_conversation": "conversation_id",
}


def build_schedulable_read(owner_text, intent, context=None, *, binding_id):
    """One exact, pure read descriptor shared by admission and due execution."""
    if (not isinstance(binding_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,159}", binding_id)
            or not isinstance(intent, dict) or intent.get("type") not in CEO_SCHEDULABLE_READ_RESOURCES):
        raise ValueError("scheduled_read_binding_or_capability_required")
    capability = intent["type"]
    if capability == "read_sam_conversation" and re.search(r"\b(?:fresh|latest|live|refresh|current|now|up.to.date)\b", str(owner_text), re.I):
        raise ValueError("scheduled_fresh_provider_history_not_qualified")
    target_key = _CEO_TARGET_ARGS.get(capability)
    allowed = {target_key} if target_key else ({"include_closed"} if capability == "read_admin_work_items" else set())
    if not isinstance(intent.get("args"), dict) or set(intent["args"]) - allowed:
        raise ValueError("scheduled_read_args_not_closed")
    plan = build_executive_plan(owner_text, intent, context, exact_read=True)
    args = dict(plan["tools"][0]["args"])
    if set(args) - allowed:
        raise ValueError("scheduled_read_args_not_closed")
    if capability == "read_admin_work_items" and "include_closed" in args and type(args["include_closed"]) is not bool:
        raise ValueError("scheduled_read_boolean_required")
    if target_key:
        target = args.get(target_key)
        if (not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,159}", target)
                or (capability == "read_sam_conversation" and (not target.isdecimal() or int(target) < 1))):
            raise ValueError("scheduled_read_exact_target_required")
        if capability in {"read_order", "read_pig"} and target != target.upper():
            raise ValueError("scheduled_read_canonical_target_required")
    resource = CEO_SCHEDULABLE_READ_RESOURCES[capability].format(binding_id=binding_id, **args)
    spec = {"intent_type": capability, "args": args, "subject": dict(plan["subject"])}
    identity = {"binding_id": binding_id, "capability": capability, "resource_id": resource, "read_spec": spec}
    subject_sha = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    coverage = {"mode": "retained_canonical", "provider_freshness": "UNOBSERVED", "complete": False} if capability == "read_sam_conversation" else None
    return {**identity, "subject_sha256": subject_sha, "plan": plan, "coverage": coverage}


def reconcile_ceo_portfolio(goals, commitments, work, *, observed_at, scope_complete, continuation=None):
    """Assess approved objectives against canonical work; never execute prose."""
    if (not isinstance(goals, list) or not isinstance(commitments, list) or not isinstance(work, list)
            or type(scope_complete) is not bool or not isinstance(observed_at, str)
            or len(goals) > 100 or len(commitments) > 500 or len(work) > 2000
            or any(not isinstance(value, dict) for value in goals + commitments + work)):
        raise ValueError("ceo_portfolio_shape_required")
    goal_ids = [row.get("goal_id") for row in goals]
    if any(not isinstance(value, str) or not value for value in goal_ids) or len(set(goal_ids)) != len(goal_ids):
        raise ValueError("ceo_portfolio_goal_identity_required")
    if any(row.get("goal_id") not in goal_ids for row in work):
        raise ValueError("ceo_portfolio_work_goal_required")
    assessments = []
    for goal in sorted(goals, key=lambda value: (-int(value.get("priority") or 0), value["goal_id"])):
        objective = goal.get("objective")
        metrics, constraints = goal.get("success_metrics"), goal.get("constraints")
        rows = [dict(row) for row in work if row["goal_id"] == goal["goal_id"]]
        waiting = []
        if not isinstance(objective, str) or not objective.strip() or not isinstance(metrics, list) or not metrics or not isinstance(constraints, list):
            waiting.append("approved_goal_charter_incomplete")
        evidence = []
        for row in rows:
            if row.get("verified_outcome") is True and row.get("outcome_evidence_id"):
                evidence.append(row["outcome_evidence_id"])
            elif row.get("reconciliation_required") is True:
                waiting.append("outcome_unknown:" + str(row.get("work_item_id") or row.get("mission_id") or "unidentified"))
            else:
                waiting.append(str(row.get("waiting_reason") or row.get("next_action") or row.get("status") or "current_outcome_unverified"))
        metric_results = []
        for metric in metrics if isinstance(metrics, list) else []:
            # Producer-bound metric evidence comes from the canonical outcome gate;
            # neither matching prose nor a delivery status can satisfy a metric.
            matches = [item for row in rows for item in (row.get("success_metric_evidence") or [])
                if isinstance(item, dict) and item.get("metric") == metric
                and item.get("satisfied") is True and item.get("outcome_evidence_id") in evidence]
            metric_results.append({"metric": metric, "satisfied": bool(matches),
                "outcome_evidence_ids": sorted({item["outcome_evidence_id"] for item in matches})})
        if not rows:
            waiting.append("no_eligible_source_linked_work_recorded")
        if metric_results and not all(item["satisfied"] for item in metric_results):
            waiting.append("success_metrics_require_canonical_outcome_evidence")
        if not scope_complete:
            waiting.append("bounded_reconciliation_continuation_pending")
        complete = (scope_complete and bool(rows) and bool(metric_results)
            and all(item["satisfied"] for item in metric_results) and not waiting)
        assessments.append({"goal_id": goal["goal_id"], "title": str(goal.get("title") or goal["goal_id"])[:500],
            "objective": objective, "constraints": constraints, "success_metrics": metric_results,
            "status": "verified_outcome" if complete else "open", "waiting_reasons": list(dict.fromkeys(waiting)),
            "work_ids": [str(row.get("work_item_id") or row.get("mission_id") or row.get("command_id") or "") for row in rows],
            "verified_outcome_evidence_ids": sorted(set(evidence)),
            "current_evidence": [item for row in rows for item in (row.get("current_evidence") or []) if isinstance(item, dict)],
            "observed_at": observed_at})
    updated = []
    for item in commitments:
        changed = dict(item)
        matching = [row for row in work if ((item.get("mission_id") and row.get("mission_id") == item["mission_id"])
            or (item.get("work_item_id") and row.get("work_item_id") == item["work_item_id"]))]
        if len(matching) == 1:
            row = matching[0]
            changed["ceo_assessment"] = {"goal_id": row["goal_id"], "status": row.get("status") or "unknown",
                "waiting_reason": row.get("waiting_reason") or row.get("next_action") or "current_outcome_unverified",
                "verified_outcome": row.get("verified_outcome") is True and bool(row.get("outcome_evidence_id")),
                "outcome_evidence_id": row.get("outcome_evidence_id"), "observed_at": observed_at}
        else:
            changed["ceo_assessment"] = {"status": "retained_waiting", "waiting_reason": "canonical_target_not_uniquely_reconciled", "observed_at": observed_at}
        updated.append(changed)
    return {"version": "charlie_ceo_portfolio_v1", "goals": assessments, "commitments": updated,
        "scope_complete": scope_complete, "continuation": continuation,
        "observed_at": observed_at, "business_completion_claim": False}


def render_ceo_portfolio(portfolio):
    if not isinstance(portfolio, dict):
        return ["Portfolio reconciliation has not yet been verified."]
    lines = []
    for goal in (portfolio.get("goals") or [])[:8]:
        reasons = goal.get("waiting_reasons") or []
        meanings = {"approved_goal_charter_incomplete": "The approved goal details are incomplete.",
            "no_eligible_source_linked_work_recorded": "No qualified next action is currently recorded.",
            "success_metrics_require_canonical_outcome_evidence": "The intended result still needs independent verification.",
            "bounded_reconciliation_continuation_pending": "The remaining review will continue automatically.",
            "authoritative_source_unavailable": "A required source could not be verified.",
            "current_outcome_unverified": "The current outcome is not yet verified.",
            "waiting_domain_outcome": "Work is progressing; its business result is not yet verified."}
        displayed = []
        for reason in reasons[:2]:
            code = str(reason).split(":", 1)[0]
            meaning = meanings.get(code)
            if code == "outcome_unknown":
                meaning = "An earlier attempt has an uncertain result and is being held."
            elif code == "domain_read_scope_unavailable":
                meaning = "A required source is not currently qualified for unattended access."
            displayed.append(meaning or "The current outcome is not yet verified.")
        state = "verified outcome" if goal.get("status") == "verified_outcome" else (" ".join(dict.fromkeys(displayed)) or "The current outcome is not yet verified.")
        lines.append(str(goal.get("title") or goal.get("goal_id"))[:160] + ": " + state[:280])
        evidence = goal.get("current_evidence") or []
        if evidence:
            lines.append(str(evidence[0].get("summary") or "Current source evidence is retained.")[:600])
    if not portfolio.get("scope_complete"):
        lines.append("The bounded portfolio review is still continuing; the unchecked scope is retained.")
    return lines or ["No active goal is currently qualified for this owner scope."]
