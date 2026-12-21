"""Single-ingress private CHARLIE Telegram executive runtime."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from modules.charlie.private_media import normalize_private_media, transcribe_voice
from modules.charlie.private_executive import build_executive_plan, build_schedulable_read, compose_executive_reply, context_after_plan, run_executive_plan
from modules.charlie.private_planner import plan_owner_intent
from modules.charlie.private_policy import (
    authenticate_private_update, authenticate_private_action_context,
    authority_for_intent, private_policy,
)
from modules.charlie.private_store import (
    bind_owner, claim_update, complete_update, create_approval_bundle, decide_bundle,
    recent_context, record_intent, record_message, record_tool_execution, stable_id,
    remember_preference,
    update_thread_context,
    request_private_ceo_wake, qualify_private_scheduled_read,
)
from modules.charlie.private_tools import TOOL_FOR_INTENT, execute_private_tool
from modules.charlie.private_response import build_executive_response_packet
from modules.charlie.executive_store import record_capability_outcome

CALLBACK_PREFIX = "cp:"


def handle_authenticated_private_action(action, authentication_payload, headers=None, *,
                                        existing_mission_id="", environ=None):
    """Run one structured private action without parsing, delivery or dispatch."""
    if not isinstance(action, dict):
        return {"success": False, "status": "private_action_mapping_required"}, 400
    context = authenticate_private_action_context(
        authentication_payload, headers, existing_mission_id, environ)
    if context is None:
        return {"success": False, "status": "private_action_authentication_or_mission_binding_denied"}, 403
    intent_type = str(action.get("action") or "")
    authority = authority_for_intent(intent_type, (), explicit_owner_command=True)
    if not authority.get("allowed"):
        return {"success": False, "status": "private_action_not_authorized"}, 403
    return execute_private_tool(intent_type, action or {}, context)


def handle_private_telegram_webhook(payload, headers=None, *, environ=None, sender=None, callback_answerer=None, store=None, event_sink=None):
    auth = authenticate_private_update(payload or {}, headers or {}, environ)
    if not auth["allowed"]:
        if auth["reason"] in {"owner_user_denied", "private_chat_binding_denied"}:
            return {"success": True, "status": "unauthorized_update_ignored"}, 200
        return {"success": False, "status": auth["reason"]}, 403
    update_id = str((payload or {}).get("update_id") or "")
    callback = (payload or {}).get("callback_query") or {}
    callback_id = str(callback.get("id") or "")
    store = store or _StoreFacade()
    claimed, claim_status = store.claim_update(update_id, callback_id)
    if claim_status >= 400:
        return claimed, claim_status
    if not claimed.get("created"):
        return {"success": True, "status": "duplicate_update_ignored"}, 200
    update_key = claimed["update_key"]
    actor, chat = auth["actor"], auth["chat"]
    binding, status = store.bind_owner(str(actor.get("id")), str(chat.get("id")), metadata={"username": str(actor.get("username") or "")[:120]})
    if status >= 400:
        store.complete_update(update_key, status="failed", result=binding)
        return binding, status
    try:
        if callback:
            result, status = _handle_callback(callback, binding, store, callback_answerer, sender, environ)
        else:
            result, status = _handle_message(payload, binding, store, sender, environ, event_sink=event_sink)
    except Exception as exc:
        result, status = {"success": False, "status": "private_charlie_runtime_failed", "error_type": exc.__class__.__name__}, 500
    durable_result = {"status": result.get("status")}
    if isinstance(result.get("callback"), dict):
        durable_result["callback"] = dict(result["callback"])
    try:
        completion, completion_status = store.complete_update(
            update_key, status="processed" if status < 400 else "failed", result=durable_result,
        )
    except Exception as exc:
        completion, completion_status = {"status": "update_complete_failed", "error_type": exc.__class__.__name__}, 503
    if completion_status >= 400 or not isinstance(completion, dict) or completion.get("success") is False:
        return {
            "success": False,
            "status": "private_update_completion_failed",
            "action_result": durable_result,
            "completion": completion if isinstance(completion, dict) else {"status": "invalid_completion_result"},
            "owner_action_replayed": False,
        }, 503
    return result, status


def _handle_message(payload, binding, store, sender, environ, *, event_sink=None):
    message = payload.get("message") or payload.get("edited_message") or {}
    update_id = str(payload.get("update_id") or "")
    text = str(message.get("text") or message.get("caption") or "").strip()
    media = normalize_private_media(payload)
    if not text and any(item.get("kind") == "voice" for item in media):
        transcription = transcribe_voice(media, private_policy(environ), environ=environ)
        text = transcription.get("text") or ""
        if not text:
            if transcription.get("model_budget_denied") is True:
                notice = str(transcription["answer"]).replace("<b>", "").replace("</b>", "")
                result, status = _reply(binding, notice, store, sender,
                    update_id, media, environ, status_code=503)
                result.update({"model_budget_denied": True,
                    "model_budget_status": transcription["status"], "request_interpreted": False})
                return result, status
            return _reply(binding, "I received the voice note, but private voice transcription is not enabled yet. Please type the instruction for now.", store, sender, update_id, media, environ)
    if not text:
        return _reply(binding, "I received the attachment. Tell me what you want me to inspect or do with it.", store, sender, update_id, media, environ)
    owner_message, message_status = store.record_message(binding["thread_id"], "owner", text, update_id=update_id, telegram_message_id=str(message.get("message_id") or ""), media=media)
    if message_status >= 400:
        return owner_message, message_status
    email_reply = _handle_email_reply(message, text, binding, owner_message, store,
                                    sender, update_id, environ)
    if email_reply is not None:
        return email_reply
    context, context_status = store.recent_context(binding["thread_id"])
    if context_status >= 400 or not isinstance(context, dict) or context.get("success") is False:
        return _reply(binding, "I could not read your retained context safely. Your commitments and follow-ups are unchanged.",
                      store, sender, update_id, [], environ, status_code=503)
    intent = plan_owner_intent(text, context, environ=environ)
    if event_sink:
        event_sink("intent_understood", {"intent_type": intent.get("type"), "confidence": intent.get("confidence"), "risk_flags": list(intent.get("risk_flags") or [])})
    intent_record, intent_status = store.record_intent(binding["thread_id"], owner_message["message_id"], intent)
    if intent_status >= 400:
        return intent_record, intent_status
    authority = authority_for_intent(intent["type"], intent.get("risk_flags"), explicit_owner_command=intent.get("explicit_owner_command", False))
    if intent["type"] == "help":
        reply = "I am CHARLIE, your private executive interface. Ask me for a CORE status, morning brief, blocked missions, owner decisions, ANALYST, workforce, a specific mission, or your open work list. Say `track ...` to save a commitment, then `complete AWI-ID` to close it."
        return _reply(binding, reply, store, sender, update_id, [], environ)
    if intent["type"] == "clarify":
        return _reply(binding, intent["args"].get("question") or "What outcome do you want?", store, sender, update_id, [], environ)
    if intent["type"] == "remember_preference" and authority["allowed"]:
        remembered, remember_status = store.remember_preference(intent["args"].get("key"), intent["args"].get("value"), owner_message["message_id"], approved=True)
        reply = "I have saved that as an approved owner preference." if remember_status < 400 else "I could not save that preference safely."
        return _reply(binding, reply, store, sender, update_id, [], environ, status_code=remember_status)
    if not authority["allowed"]:
        bundle = _approval_for_intent(binding["thread_id"], intent, store)
        reply = "I have prepared this as an owner decision instead of executing it. Confirm it from the decision card after checking the exact action."
        return _reply(binding, reply, store, sender, update_id, [], environ, reply_markup=_bundle_keyboard(bundle))
    if intent["type"] == "schedule_follow_up":
        source = environ if environ is not None else __import__("os").environ
        if source.get("CHARLIE_CEO_WORKER_ENABLED") != "1":
            return _reply(binding, "Automatic follow-ups are not active. I have not promised or changed a scheduled check.", store, sender, update_id, [], environ)
        delay = max(1, min(int(intent["args"].get("delay_minutes") or 1), 10080))
        request_text = str(intent["args"].get("request") or "").strip()[:1000]
        read_intent = plan_owner_intent(request_text, context, environ=environ)
        confidence = read_intent.get("confidence")
        if (type(confidence) not in (int, float) or not .96 <= confidence <= 1
                or not isinstance(read_intent.get("args"), dict)):
            return _reply(binding, "What exact read-only item should I check at that time?", store, sender, update_id, [], environ)
        try:
            descriptor = build_schedulable_read(request_text, read_intent, context, binding_id=binding["binding_id"])
            qualify = getattr(store, "qualify_private_scheduled_read", None)
            if not callable(qualify):
                raise ValueError("scheduled_read_qualification_unavailable")
            active_subject = (context.get("open_context") or {}).get("active_subject")
            retained_goal = active_subject.get("goal_id") if isinstance(active_subject, dict) else None
            qualified, qualification_status = qualify(binding["binding_id"], descriptor, owner_message["message_id"], goal_id=retained_goal)
            if (qualification_status >= 400 or qualified.get("allowed") is not True
                    or qualified.get("binding_id") != binding["binding_id"]
                    or not isinstance(qualified.get("goal_id"), str) or not qualified["goal_id"]
                    or not isinstance(qualified.get("policy_id"), str) or not qualified["policy_id"]
                    or not isinstance(qualified.get("scope_hash"), str) or len(qualified["scope_hash"]) != 64):
                raise ValueError("scheduled_read_not_qualified")
        except (ValueError, KeyError, TypeError) as exc:
            if str(exc) == "scheduled_fresh_provider_history_not_qualified":
                return _reply(binding, "I can check retained canonical conversation records, but I cannot promise refreshed Chatwoot history or provider freshness. I have not scheduled that fresh-provider request.", store, sender, update_id, [], environ)
            return _reply(binding, "That exact follow-up is not currently qualified for an unambiguous owner goal and read scope. Which approved goal and item do you mean? I have not scheduled it.", store, sender, update_id, [], environ)
        due_at = datetime.now(timezone.utc) + timedelta(minutes=delay)
        open_context = dict(context.get("open_context") or {})
        follow_up = {
            "follow_up_id": stable_id("FOLLOWUP", binding["thread_id"], owner_message["message_id"], due_at.isoformat()),
            "request": request_text, "binding_id": binding["binding_id"], "goal_id": qualified["goal_id"],
            "read_spec": descriptor["read_spec"], "resource_id": descriptor["resource_id"],
            "read_subject_sha256": descriptor["subject_sha256"],
            "qualified_policy_id": qualified["policy_id"], "qualified_scope_hash": qualified["scope_hash"],
            "due_at": due_at.isoformat(), "status": "pending", "source_message_id": owner_message["message_id"],
        }
        open_context.update({"goal": follow_up["request"], "stage": "monitoring", "updated_at": datetime.now(timezone.utc).isoformat()})
        updated, updated_status = store.update_thread_context(binding["thread_id"], open_context, summary=follow_up["request"], append_scheduled_read=follow_up)
        saved = updated_status < 400 and updated.get("success") is True
        summary = (f"I will check {follow_up['request']} again in {delay} minute(s) and report through your private CHARLIE channel."
                   if saved else "I could not save that follow-up safely. Your existing follow-ups are unchanged.")
        if saved and descriptor.get("coverage"):
            summary += " This reads retained canonical conversation records; it does not refresh Chatwoot, and provider freshness is unverified."
        result = {"success": saved, "status": updated.get("status"), "summary": summary, "follow_up": follow_up if saved else None}
        store.record_tool_execution(intent_record["intent_id"], "schedule_follow_up", authority["tier"], intent.get("args") or {}, result, status="succeeded" if saved else "failed")
        return _reply(binding, result["summary"], store, sender, update_id, [], environ, status_code=updated_status)
    if intent["type"] in {"read_email_admin", "read_admin_work_items", "read_admin_work_item", "create_admin_work_item", "complete_admin_work_item", "resume_admin_work_item"}:
        if not authority["allowed"]:
            return _reply(binding, "That work-list action needs an explicit owner instruction.", store, sender, update_id, [], environ, status_code=403)
        result, status = execute_private_tool(intent["type"], intent.get("args") or {}, {
            "binding_id": binding.get("binding_id"), "source_message_id": owner_message.get("message_id"),
            "intent_id": intent_record.get("intent_id"), "recorder": store.record_tool_execution,
            "event_sink": event_sink,
        })
        store.record_tool_execution(
            intent_record["intent_id"], TOOL_FOR_INTENT.get(intent["type"], intent["type"]),
            authority["tier"], intent.get("args") or {}, result,
            status="succeeded" if status < 400 else "failed",
        )
        item = result.get("work_item") or {}
        if item.get("work_item_id"):
            durable_context = dict(context.get("open_context") or {})
            durable_context.update({"active_subject": {"type": "admin_work", "work_item_id": item["work_item_id"]},
                                    "last_intent": intent["type"]})
            store.update_thread_context(binding["thread_id"], durable_context)
        reply = result.get("summary") or "I could not update your CHARLIE work list safely."
        return _reply(binding, reply, store, sender, update_id, [], environ, status_code=status,
                      reply_markup=result.get("reply_markup"), email_items=result.get("email_items"))
    if intent["type"].startswith("read_") or intent["type"] in {"investigate", "executive_brief"}:
        plan = build_executive_plan(text, intent, context)
        evidence = run_executive_plan(plan, intent_record["intent_id"], recorder=store.record_tool_execution, event_sink=event_sink,
                                      runtime_context={"binding_id": binding["binding_id"], "source_message_id": owner_message["message_id"]})
        if hasattr(store, "record_capability_outcome"):
            for item in evidence:
                agent = (item.get("result") or {}).get("agent") if isinstance(item.get("result"), dict) else None
                if isinstance(agent, dict) and agent.get("agent_id"):
                    store.record_capability_outcome(
                        f"agent.{agent['agent_id']}.{agent.get('capability') or 'investigate'}",
                        clean_pass=item.get("success") is True,
                        escaped_defect=int(item.get("status") or 0) >= 500,
                        evidence_version="shared_agent_runtime_v1",
                    )
        reply = compose_executive_reply(plan, evidence, environ=environ)
        durable_context = context_after_plan(plan, evidence)
        if hasattr(store, "update_thread_context"):
            store.update_thread_context(binding["thread_id"], durable_context, summary=str(durable_context.get("goal") or "")[:1000])
        status_code = 200 if evidence and evidence[0].get("success") else int((evidence[0] if evidence else {}).get("status") or 503)
        packet = build_executive_response_packet(reply, plan=plan, evidence=evidence, context=durable_context, action_status_code=status_code)
        return _reply(binding, reply, store, sender, update_id, [], environ, status_code=status_code, executive_packet=packet)
    result, status = execute_private_tool(intent["type"], intent.get("args") or {})
    store.record_tool_execution(intent_record["intent_id"], TOOL_FOR_INTENT.get(intent["type"], intent["type"]), authority["tier"], intent.get("args") or {}, result, status="succeeded" if status < 400 else "failed")
    if hasattr(store, "update_thread_context"):
        plan = build_executive_plan(text, intent, context)
        durable_context = context_after_plan(plan, [{
            "step": 1, "intent_type": intent["type"], "tool": TOOL_FOR_INTENT.get(intent["type"], intent["type"]),
            "success": status < 400 and result.get("success") is not False, "status": status, "result": result,
        }])
        store.update_thread_context(binding["thread_id"], durable_context, summary=str(durable_context.get("goal") or "")[:1000])
    if hasattr(store, "record_capability_outcome"):
        store.record_capability_outcome(
            f"private.{TOOL_FOR_INTENT.get(intent['type'], intent['type'])}",
            clean_pass=status < 400 and result.get("success") is not False,
            escaped_defect=status >= 500,
            evidence_version="charlie_private_executive_v2",
        )
    reply = result.get("summary") or "The action completed." if status < 400 else result.get("summary") or "I could not complete that safely."
    packet = build_executive_response_packet(reply, plan=plan if 'plan' in locals() else None, evidence=[{
        "intent_type": intent["type"], "tool": TOOL_FOR_INTENT.get(intent["type"], intent["type"]), "success": status < 400 and result.get("success") is not False, "status": status, "result": result,
    }], context=durable_context if 'durable_context' in locals() else {}, action_status_code=status)
    return _reply(binding, reply, store, sender, update_id, [], environ, status_code=status, executive_packet=packet)


def _handle_callback(callback, binding, store, callback_answerer, sender, environ):
    data = str(callback.get("data") or "")
    if data.startswith("ef:"):
        return _handle_email_callback(callback, binding, store, callback_answerer, sender, environ)
    if data.startswith("aw:"):
        import re
        match = re.fullmatch(r"aw:(AWI-[A-F0-9]{20}):([A-F0-9]{12})", data)
        if not match:
            return {"success": False, "status": "private_callback_invalid"}, 400
        answer = callback_answerer or answer_private_callback
        answer(str(callback.get("id") or ""), environ=environ)
        message, status = store.record_message(binding["thread_id"], "owner", f"Retry read-only review {match[1]}",
            update_id=f"callback-{callback.get('id')}")
        if status >= 400:
            return message, status
        args = {
            "work_item_id": match[1], "expected_version": match[2],
        }
        intent, status = store.record_intent(binding["thread_id"], message["message_id"], {
            "type": "resume_admin_work_item", "args": args, "confidence": 1,
        })
        if status >= 400:
            return intent, status
        result, status = execute_private_tool("resume_admin_work_item", args, {
            "binding_id": binding["binding_id"], "intent_id": intent["intent_id"],
            "recorder": store.record_tool_execution,
        })
        return _reply(binding, result.get("summary") or "That work decision is stale or unavailable; no new review was started.",
                      store, sender, f"callback-{callback.get('id')}", [], environ,
                      status_code=status, reply_markup=result.get("reply_markup"))
    if data.startswith("cm:"):
        return _handle_mission_callback(callback, binding, store, callback_answerer, sender, environ)
    if not data.startswith(CALLBACK_PREFIX):
        return {"success": False, "status": "private_callback_invalid"}, 400
    parts = data.split(":")
    if len(parts) != 3 or parts[2] not in {"approve", "reject", "defer"}:
        return {"success": False, "status": "private_callback_invalid"}, 400
    answer = callback_answerer or answer_private_callback
    answer(str(callback.get("id") or ""), environ=environ)
    decided, status = store.decide_bundle(parts[1], parts[2])
    if status >= 400:
        return _reply(binding, "That decision is stale, expired, or already handled. I made no change.", store, sender, f"callback-{callback.get('id')}", [], environ)
    if hasattr(store, "record_capability_outcome"):
        store.record_capability_outcome(
            "charlie.owner_decision_quality", clean_pass=parts[2] == "approve",
            human_edit=parts[2] == "reject", evidence_version="charlie_private_executive_v2",
        )
    # Bundles deliberately record the decision. Red-zone execution remains outside this runtime.
    text = {"approve": "Decision approved and recorded. The protected action has not been executed automatically.", "reject": "Decision rejected and recorded.", "defer": "Decision deferred. I will leave it pending for your next review."}[parts[2]]
    return _reply(binding, text, store, sender, f"callback-{callback.get('id')}", [], environ)


def _email_feedback_context(binding, message_id, owner_message_id=""):
    return {"binding_id": binding.get("binding_id"),
        "telegram_chat_id": str(binding.get("telegram_chat_id") or ""),
        "telegram_message_id": message_id, "source_message_id": owner_message_id}


def _email_feedback_failure(binding, result, status, store, sender, update_id, environ):
    if result.get("status") == "email_feedback_ambiguous":
        text = "That brief contains more than one email. Use the button for the email you want to discuss."
    elif status >= 500:
        text = "I could not save or verify this feedback safely. Please keep your note; I have not claimed it was saved."
    else:
        text = "That email card is out of date or unavailable. Ask for your latest email brief, then use its buttons."
    return _reply(binding, text, store, sender, update_id, [], environ, status_code=status)


def _handle_email_callback(callback, binding, store, callback_answerer, sender, environ):
    """No parsed commands: four closed actions on one verified delivered email."""
    import re
    match = re.fullmatch(r"ef:(AWI-[A-F0-9]{20}):([A-F0-9]{12}):(details|useful|irrelevant|note)",
                         str(callback.get("data") or ""))
    origin_id = (callback.get("message") or {}).get("message_id")
    if not match or type(origin_id) is not int or origin_id <= 0:
        return {"success": False, "status": "private_callback_invalid"}, 400
    update_id = f"callback-{callback.get('id')}"
    args = {"work_item_id": match[1], "expected_version": match[2]}
    context = _email_feedback_context(binding, origin_id)
    resolved, status = execute_private_tool("read_email_feedback", args, context)
    answer = callback_answerer or answer_private_callback
    answer(str(callback.get("id") or ""), environ=environ)
    if status >= 400 or resolved.get("success") is not True:
        return _email_feedback_failure(binding, resolved, status, store, sender, update_id, environ)
    from modules.charlie.email_store import render_email_card, email_feedback_keyboard
    item, descriptors = resolved["item"], resolved["email_items"]
    if match[3] == "details":
        return _reply(binding, render_email_card(item), store, sender, update_id, [], environ,
                      reply_markup=email_feedback_keyboard(descriptors), email_items=descriptors)
    if match[3] == "note":
        prompt = "FEEDBACK\nEmail: " + str(item.get("subject") or "Subject not retained")[:240]
        prompt += "\n\nReply to this message with your feedback about this email."
        return _reply(binding, prompt, store, sender, update_id, [], environ,
            reply_markup={"force_reply": True, "selective": True,
                "input_field_placeholder": "Your feedback about this email"}, email_items=descriptors)
    kind = match[3]
    owner_message, code = store.record_message(binding["thread_id"], "owner",
        "Email feedback: " + ("useful" if kind == "useful" else "not relevant"), update_id=update_id,
        metadata={"email_feedback": {**descriptors[0], "kind": kind}})
    if code >= 400:
        return owner_message, code
    result, status = execute_private_tool("record_email_feedback", {**args, "kind": kind},
        _email_feedback_context(binding, origin_id, owner_message["message_id"]))
    if status >= 400 or result.get("success") is not True:
        return _email_feedback_failure(binding, result, status, store, sender, update_id, environ)
    text = ("Thanks — I’ve noted that this email was useful." if kind == "useful"
            else "Noted — I’ve recorded that this email is not relevant to you.")
    return _reply(binding, text, store, sender, update_id, [], environ)


def _handle_email_reply(message, text, binding, owner_message, store, sender, update_id, environ):
    """Only a unique delivered email reply becomes a note; other chat stays normal."""
    origin_id = (message.get("reply_to_message") or {}).get("message_id")
    if type(origin_id) is not int or origin_id <= 0:
        return None
    context = _email_feedback_context(binding, origin_id, owner_message["message_id"])
    resolved, status = execute_private_tool("read_email_feedback", {}, context)
    if status == 404 and resolved.get("status") == "email_feedback_not_target":
        return None
    if status >= 400 or resolved.get("success") is not True:
        return _email_feedback_failure(binding, resolved, status, store, sender, update_id, environ)
    if len(text) > 1200:
        return _reply(binding, "Please keep this email feedback to 1,200 characters or less and reply to the email card again.",
                      store, sender, update_id, [], environ, status_code=400)
    target = resolved["email_items"][0]
    result, status = execute_private_tool("record_email_feedback", {
        "work_item_id": target["work_item_id"], "expected_version": target["version"],
        "kind": "note", "note": text}, context)
    if status >= 400 or result.get("success") is not True:
        return _email_feedback_failure(binding, result, status, store, sender, update_id, environ)
    subject = str(resolved["item"].get("subject") or "Subject not retained")[:240]
    return _reply(binding, "Feedback saved\nEmail: " + subject + "\n\nI’ve kept your note with this email.",
                  store, sender, update_id, [], environ)


def _handle_mission_callback(callback, binding, store, callback_answerer, sender, environ):
    """Execute a generation-bound CORE decision through CHARLIE's owner channel."""
    from modules.charlie.mission_store import (
        get_mission, list_missions, record_mission_review_decision, update_mission_status,
    )
    from scripts.charlie_mission_telegram import handle_callback

    answer = callback_answerer or answer_private_callback
    answer(str(callback.get("id") or ""), environ=environ)
    result, mission = handle_callback(
        str(callback.get("data") or ""),
        list_loader=list_missions,
        get_loader=get_mission,
        status_updater=update_mission_status,
        review_updater=record_mission_review_decision,
    )
    mission_status = str((mission or {}).get("status") or "unknown")
    if result.ok:
        text = f"CHARLIE recorded {result.action.replace('_', ' ')} for {result.mission_id}. CORE now shows {mission_status}."
        action_status = 200
    else:
        text = f"I did not apply that decision: {result.reason.replace('_', ' ')}. No protected action was taken."
        action_status = 409
    reply, send_status = _reply(
        binding, text, store, sender, f"callback-{callback.get('id')}", [], environ,
        status_code=action_status,
    )
    reply["callback"] = {
        "ok": result.ok,
        "action": result.action,
        "reason": result.reason,
        "mission_id": result.mission_id,
        "mission_status": mission_status,
    }
    return reply, send_status


def _approval_for_intent(thread_id, intent, store):
    state_hash = stable_id("STATE", intent["type"], json.dumps(intent.get("args") or {}, sort_keys=True))
    args = intent.get("args") or {}
    protected = str(args.get("protected_action") or "protected action").replace("_", " ")
    target = args.get("order_id") or args.get("conversation_id") or args.get("mission_id") or "target not supplied"
    title = {
        "customer_send": "Customer message authority",
        "public_post": "Public post authority",
        "payment": "Payment authority",
        "reservation": "Stock reservation authority",
        "lifecycle_write": "Farm lifecycle authority",
    }.get(args.get("protected_action"), "Protected business authority")
    summary = f"{args.get('action_summary') or protected}. Target: {target}."
    result, _ = store.create_approval_bundle(thread_id, title, summary, [{"intent": intent["type"], "args": args}], {"recommended": f"Review the {protected}, confirm the target, then authorize."}, state_hash)
    return result


def _bundle_keyboard(bundle):
    bundle_id = str(bundle.get("bundle_id") or "")
    if not bundle_id:
        return None
    return {"inline_keyboard": [[
        {"text": "Approve", "callback_data": f"{CALLBACK_PREFIX}{bundle_id}:approve"},
        {"text": "Reject", "callback_data": f"{CALLBACK_PREFIX}{bundle_id}:reject"},
        {"text": "Later", "callback_data": f"{CALLBACK_PREFIX}{bundle_id}:defer"},
    ]]}


def _reply(binding, text, store, sender, update_id, media, environ, *, reply_markup=None, status_code=200, executive_packet=None, email_items=None):
    text = str(text or "")[:3900]
    packet = executive_packet or build_executive_response_packet(text, action_status_code=status_code)
    descriptors = []
    if email_items:
        from modules.charlie.email_store import email_feedback_items
        descriptors = email_feedback_items(email_items)
    send = sender or send_private_telegram_message
    sent, send_status = send(binding.get("telegram_chat_id") or "", text, reply_markup=reply_markup, environ=environ)
    metadata = {"send_status": sent.get("status"), "executive_packet": packet}
    delivered_id = ""
    receipt_ok = False
    if descriptors:
        receipt_ok = (send_status < 400 and sent.get("success") is True
            and type(sent.get("telegram_message_id")) is int and sent["telegram_message_id"] > 0
            and str(sent.get("telegram_chat_id")) == str(binding.get("telegram_chat_id"))
            and type(sent.get("telegram_date")) is int and sent["telegram_date"] > 0)
        if descriptors and receipt_ok:
            metadata.update(email_items=descriptors, delivery_receipt={key: sent[key] for key in
                ("telegram_message_id", "telegram_chat_id", "telegram_date")})
            delivered_id = str(sent["telegram_message_id"])
    try:
        recorded, recorded_status = store.record_message(binding["thread_id"], "charlie", text, update_id=f"reply-{update_id}", media=media, metadata=metadata,
                                                         **({"telegram_message_id": delivered_id} if delivered_id else {}))
    except Exception:
        if not descriptors:
            raise
        recorded, recorded_status = {"success": False}, 503
    if descriptors and (not receipt_ok or recorded_status >= 400
            or not isinstance(recorded, dict) or recorded.get("success") is not True
            or not recorded.get("message_id")):
        # A visible email card must not imply that its feedback target was saved.
        # The provider action has already happened; uncertainty never resends it.
        return {"success": False, "status": "email_reply_retention_unknown" if receipt_ok else "email_reply_delivery_unverified",
            "action_status_code": status_code, "reply": text,
            "provider_receipt_verified": receipt_ok,
            "delivery_receipt": metadata.get("delivery_receipt"),
            "reconciliation_required": True, "retry_permitted": False}, 503
    source = __import__("os").environ if environ is None else environ
    if (source.get("CHARLIE_CEO_WORKER_ENABLED") == "1" and recorded_status < 400
            and recorded.get("message_id") and hasattr(store, "request_private_ceo_wake")):
        # Conversation changes are already committed. Unknown wake acknowledgments
        # are not retried; normal native reconciliation remains independent.
        try:
            store.request_private_ceo_wake(binding.get("binding_id"))
        except Exception:
            # A committed reply must not become an apparent send failure. Other
            # hosted workers still reconcile the canonical state independently.
            __import__("logging").getLogger(__name__).error(
                "CHARLIE CEO wake unconfirmed; native reconciliation remains due")
    return {
        "success": send_status < 400,
        "status": sent.get("status") if send_status >= 400 else "private_charlie_replied",
        "action_status_code": status_code,
        "reply": text,
        "executive_packet": packet,
    }, send_status


def send_private_telegram_message(chat_id, text, reply_markup=None, environ=None):
    policy = private_policy(environ)
    if not policy["enabled"]:
        return {"success": False, "status": "private_charlie_not_ready"}, 503
    body = {"chat_id": str(chat_id), "text": str(text)[:3900], "disable_web_page_preview": True}
    if reply_markup:
        body["reply_markup"] = reply_markup
    request = urllib.request.Request(f"https://api.telegram.org/bot{policy['token']}/sendMessage", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            parsed = json.loads(response.read().decode() or "{}")
    except (OSError, ValueError, urllib.error.HTTPError):
        return {"success": False, "status": "private_telegram_send_failed"}, 502
    delivered = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
    return {"success": parsed.get("ok") is True,
        "status": "private_telegram_sent" if parsed.get("ok") is True else "private_telegram_rejected",
        "telegram_message_id": delivered.get("message_id"),
        "telegram_chat_id": (delivered.get("chat") or {}).get("id"),
        "telegram_date": delivered.get("date")}, 200 if parsed.get("ok") is True else 502


def answer_private_callback(callback_id, *, environ=None):
    policy = private_policy(environ)
    if not policy["enabled"] or not callback_id:
        return {"success": False, "status": "private_callback_not_ready"}, 503
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{policy['token']}/answerCallbackQuery",
        data=json.dumps({"callback_query_id": str(callback_id)}).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            parsed = json.loads(response.read().decode() or "{}")
    except (OSError, ValueError, urllib.error.HTTPError):
        return {"success": False, "status": "private_callback_ack_failed"}, 502
    return {"success": parsed.get("ok") is True, "status": "private_callback_acknowledged"}, 200 if parsed.get("ok") is True else 502


class _StoreFacade:
    claim_update = staticmethod(claim_update)
    complete_update = staticmethod(complete_update)
    bind_owner = staticmethod(bind_owner)
    record_message = staticmethod(record_message)
    recent_context = staticmethod(recent_context)
    record_intent = staticmethod(record_intent)
    record_tool_execution = staticmethod(record_tool_execution)
    create_approval_bundle = staticmethod(create_approval_bundle)
    decide_bundle = staticmethod(decide_bundle)
    remember_preference = staticmethod(remember_preference)
    update_thread_context = staticmethod(update_thread_context)
    request_private_ceo_wake = staticmethod(request_private_ceo_wake)
    qualify_private_scheduled_read = staticmethod(qualify_private_scheduled_read)
    record_capability_outcome = staticmethod(record_capability_outcome)
