"""Structured intent planner for Charl's private CHARLIE conversation."""

from __future__ import annotations

from modules.oom_sakkie.model_budget import budgeted_urlopen

import json
import math
import re
import urllib.request

from modules.charlie.private_policy import private_policy
from modules.charlie.mission_identity import extract_mission_id, extract_mission_ids, has_malformed_mission_id

ALLOWED_INTENTS = {
    "help", "investigate", "executive_brief", "read_core_status", "read_queue", "read_blocked",
    "read_mission", "read_workforce", "read_analyst", "read_decisions",
    "read_business_status", "read_sam_status", "read_beacon_status", "read_orders_status", "read_farm_status",
    "create_mission", "approve_mission", "pause_mission", "reject_mission", "send_back_mission", "clarify",
    "remember_preference",
    "protected_business_action",
    "read_order", "read_pig", "prepare_order_pack", "prepare_beacon_draft", "read_trust", "schedule_follow_up", "read_sam_conversation",
    "read_admin_work_items", "create_admin_work_item", "complete_admin_work_item",
    "read_admin_work_item", "resume_admin_work_item",
}


def plan_owner_intent(text, context=None, *, environ=None, http_open=None):
    text = str(text or "").strip()
    deterministic = _deterministic_plan(text, context or {})
    policy = private_policy(environ)
    if not policy["llm_enabled"] or (deterministic["confidence"] >= 0.92 and not _admin_subject(text, context or {})):
        return deterministic
    llm = _llm_plan(text, context or {}, policy, environ=environ, http_open=http_open)
    return llm if llm.get("type") in ALLOWED_INTENTS else deterministic


def _deterministic_plan(text, context):
    lower = text.lower().strip()
    mission_id = _mission_id(text, context)
    open_context = context.get("open_context") if isinstance(context.get("open_context"), dict) else {}
    active_subject = open_context.get("active_subject") if isinstance(open_context.get("active_subject"), dict) else {}
    order_match = re.search(r"\bORD-[A-Z0-9-]{6,40}\b", text, re.I)
    order_id = order_match.group(0).upper() if order_match else ""
    pig_match = re.search(r"\b(?:pig|tag)\s*(?:id|number|no\.?|#)?\s*[:#-]?\s*([A-Z0-9-]{2,40})\b", text, re.I)
    pig_id = pig_match.group(1).upper() if pig_match else ""
    conversation_match = re.search(r"(?:conversation|chat\s*id)\s*[:#-]?\s*(\d{2,20})", text, re.I)
    if lower in {"/start", "/help", "help", "what can you do"}:
        return _intent("help", 1)
    if lower.startswith(("remember that ", "remember this: ", "my preference is ")):
        preference = re.sub(r"^(remember that|remember this:|my preference is)\s*", "", text, flags=re.I).strip()
        return _intent("remember_preference", .98, {"key": "owner_instruction", "value": preference[:2000]}, explicit=True)
    follow_up = re.search(r"(?:check|remind me|follow up)(?:\s+on)?\s+(.+?)\s+in\s+(\d+)\s*(minute|minutes|hour|hours)\b", text, re.I)
    if follow_up:
        amount = min(10080, int(follow_up.group(2)))
        minutes = amount * 60 if follow_up.group(3).lower().startswith("hour") else amount
        return _intent("schedule_follow_up", .99, {"request": follow_up.group(1).strip()[:1000], "delay_minutes": minutes}, explicit=True)
    admin = _admin_subject(text, context)
    if admin:
        return _admin_plan(text, admin)
    if (re.fullmatch(r"(?:please\s+)?(?:review|check|audit)\s+.+", lower)
            and ("charlie render release" in lower or "first real delegated task loop" in lower or "pr #1498" in lower)
            and not _admin_ambiguous(text)):
        return _intent("create_admin_work_item", .99, {
            "title": "Review PR #1498 against CHARLIE Render Release 1",
            "details": text[:4000], "worker_type": "release_pr_scope_review",
        }, explicit=True)
    if lower in {"my completed work", "my completed tasks", "all my work", "all my tasks"}:
        return _intent("read_admin_work_items", .99, {"include_closed": True})
    if lower in {"my tasks", "my work", "my open work", "show my tasks", "show my work", "what am i tracking", "what work is open", "/tasks", "/work"} or re.search(r"\b(?:show|list|read)\b.*\b(?:my tasks|my work|open work|work items)\b", lower):
        return _intent("read_admin_work_items", .99)
    capture = re.match(r"^(?:track|add (?:a )?task|create (?:a )?task|remember to|log this)\s*[:,-]?\s*(.+)$", text, re.I)
    if capture:
        title = capture.group(1).strip()
        if len(title) >= 3:
            return _intent("create_admin_work_item", .99, {"title": title[:500], "details": title[:4000]}, explicit=True)
    protected = _protected_action(text)
    if protected:
        protected_args = {"action_summary": text[:2000], "protected_action": protected}
        protected_order = re.search(r"\bORD-[A-Z0-9-]{6,40}\b", text, re.I)
        protected_conversation = re.search(r"(?:conversation|chat\s*id)\s*[:#-]?\s*(\d{2,20})", text, re.I)
        if protected_order:
            protected_args["order_id"] = protected_order.group(0).upper()
        if protected_conversation:
            protected_args["conversation_id"] = protected_conversation.group(1)
        return _intent("protected_business_action", .99, protected_args, [protected], explicit=True)
    if lower in {"/brief", "brief", "morning charlie", "what happened overnight", "give me the morning brief"} or "morning brief" in lower:
        return _intent("executive_brief", .99)
    active_mission_question = "mission" in lower and any(
        phrase in lower for phrase in ("running now", "active mission", "currently running", "running mission", "working on now")
    )
    if active_mission_question or lower in {"/status", "status", "where are we", "what is happening", "what's happening"} or "core doing" in lower or ("core" in lower and any(word in lower for word in ("happening", "status", "running", "doing", "progress"))):
        return _intent("read_core_status", .98)
    if lower in {"why", "why?", "what changed", "any update", "update", "how is it going", "what happens next"}:
        if active_subject.get("type") == "mission" and active_subject.get("mission_id"):
            return _intent("read_mission", .98, {"mission_id": active_subject["mission_id"]})
        if open_context.get("last_intent") in {"read_core_status", "executive_brief"}:
            return _intent("read_core_status", .98)
    if lower in {"/business", "business", "business status", "how is the business"}:
        return _intent("read_business_status", .98)
    if lower in {"/sam", "sam", "sam status", "how is sam"} or "livestock sales agent" in lower:
        return _intent("read_sam_status", .98)
    if conversation_match:
        return _intent("read_sam_conversation", .99, {"conversation_id": conversation_match.group(1)})
    if lower in {"/beacon", "beacon", "beacon status", "marketing status"} or "how is beacon" in lower:
        return _intent("read_beacon_status", .98)
    if lower in {"/orders", "orders", "orders status", "sales orders"}:
        return _intent("read_orders_status", .98)
    if order_id and any(word in lower for word in ("prepare", "generate", "document", "paperwork", "sales pack")):
        return _intent("prepare_order_pack", .99, {"order_id": order_id}, explicit=True)
    if order_id:
        return _intent("read_order", .99, {"order_id": order_id})
    if pig_id:
        return _intent("read_pig", .99, {"pig_id": pig_id})
    if lower.startswith(("draft a beacon post", "draft beacon post", "prepare a beacon post", "write a beacon post")):
        brief = re.sub(r"^(draft a beacon post|draft beacon post|prepare a beacon post|write a beacon post)(?:\s+(?:about|for))?\s*", "", text, flags=re.I)
        lane = "meat_launch" if "meat" in lower else "live_stock_awareness"
        return _intent("prepare_beacon_draft", .98, {"brief": brief[:1200], "campaign_lane": lane}, explicit=True)
    if lower in {"trust", "trust status", "charlie trust", "autonomy status"} or "capability trust" in lower:
        return _intent("read_trust", .98)
    if lower in {"/farm", "farm", "farm status", "farm operations"}:
        return _intent("read_farm_status", .98)
    if _farm_domain_question(lower):
        return _intent("read_farm_status", .96, {"owner_question": text[:3000]})
    if lower in {"/queue", "queue", "/next", "/missions", "missions"} or "missions in the queue" in lower:
        return _intent("read_queue", .98)
    if lower in {"/blocked", "blocked"} or "blocked missions" in lower:
        return _intent("read_blocked", .98)
    if lower in {"/workforce", "workforce"} or "agents performing" in lower:
        return _intent("read_workforce", .97)
    if lower in {"/analyst", "analyst"} or "analyst suggestions" in lower:
        return _intent("read_analyst", .97)
    if lower in {"/decisions", "decisions", "/review", "review", "what needs me"} or "need my decision" in lower:
        return _intent("read_decisions", .97)
    if lower.startswith(("create a mission", "create mission", "/mission ", "log a mission", "add a mission")):
        body = re.sub(r"^(create a mission|create mission|/mission|log a mission|add a mission)(?:\s+(?:for|to))?\s*", "", text, flags=re.I)
        return _intent("create_mission", .98, {"title": body[:180], "raw_text": body[:6000]}, explicit=True)
    if len(extract_mission_ids(text)) > 1 and any(word in lower for word in ("why", "explain", "status", "happening", "mission", "approve", "pause", "reject")):
        return _intent("clarify", .99, {"question": "Send one complete CORE mission ID so I act on exactly one mission."})
    if has_malformed_mission_id(text) and any(word in lower for word in ("why", "explain", "status", "happening", "mission", "approve", "pause", "reject")):
        return _intent("clarify", .99, {"question": "Send the complete CORE mission ID exactly as shown, including every hyphen and suffix."})
    if mission_id and any(word in lower for word in ("why", "explain", "status", "happening", "mission")):
        return _intent("read_mission", .97, {"mission_id": mission_id})
    action_map = {"approve": "approve_mission", "pause": "pause_mission", "reject": "reject_mission", "send back": "send_back_mission", "return": "send_back_mission"}
    if mission_id:
        for phrase, intent_type in action_map.items():
            if lower.startswith(phrase) or f" {phrase} " in f" {lower} ":
                return _intent(intent_type, .98, {"mission_id": mission_id}, explicit=True)
    if lower in {"please sort it", "sort it", "fix it", "do it"}:
        return _intent("clarify", .4, {"question": "I want to act on the right thing. Which outcome or active item do you mean?"})
    if len(lower.split()) >= 3:
        return _intent("investigate", .7, {"owner_question": text[:3000]})
    return _intent("clarify", .45, {"question": "Tell me the outcome or question you want me to investigate."})



def _admin_subject(text, context):
    ids = re.findall(r"\bAWI-[A-F0-9]{20}\b", text, re.I)
    mentions = re.findall(r"\bAWI-[A-Z0-9-]+", text, re.I)
    if mentions:
        if len(ids) != len(mentions) or len(set(value.upper() for value in ids)) != 1:
            return {"ambiguous": True}
        return {"work_item_id": ids[0].upper(), "reference": "explicit"}
    active = (context.get("open_context") or {}).get("active_subject") or {}
    if (active.get("type") == "admin_work" and re.fullmatch(r"AWI-[A-F0-9]{20}", str(active.get("work_item_id") or ""), re.I)
            and (re.search(r"\b(?:it|this task|that task|this item|dit|hierdie taak|daardie taak)\b", text, re.I)
                 or text.lower().strip() in {"any update", "what happens next", "what next", "how is it going", "en nou", "enige nuus"})):
        return {"work_item_id": active["work_item_id"].upper(), "reference": "active"}
    return None


def _admin_ambiguous(text):
    # Whole utterance safeguards: a command embedded in a condition, negation,
    # quotation, status question or protected action never becomes a ledger write.
    return bool(re.search(r"[?\"“”]|\b(?:not|never|don't|dont|do not|if|unless|when|until|before|after|once|provided|assuming|later|tomorrow|sodra|mits|nadat|voordat|nie|moenie|as|indien|tensy|wanneer|eers|deploy|merge|migrate|restart|delete|send|publish|pay)\b", text, re.I))


def _admin_plan(text, subject):
    if subject.get("ambiguous"):
        return _intent("clarify", .99, {"question": "Which single complete AWI ID should I act on?"})
    args = {"work_item_id": subject["work_item_id"]}
    value = text.strip().lower()
    # 'as' is a completion complement in English, not an Afrikaans condition;
    # accept it ONLY in the complete positive grammar below, never by prefix.
    target = re.escape(subject["work_item_id"].lower()) if subject["reference"] == "explicit" else r"(?:it|this task|that task|this item|dit|hierdie taak|daardie taak)"
    prefix = r"(?:(?:please|asseblief)\s+)?"
    suffix = r"(?:\s+(?:please|asseblief))?[.!]?"
    complete = prefix + r"(?:(?:complete|finish|close|voltooi|sluit)\s+" + target + r"|(?:mark|merk)\s+" + target + r"\s+(?:(?:as|als)\s+)?(?:done|complete|completed|finished|klaar|voltooi|afgehandel))" + suffix
    retry = prefix + r"(?:resume|retry|continue|hervat|herprobeer|probeer weer)\s+" + target + r"(?:\s+(?:review|check|audit|hersien|kontroleer)\s+[^?\"“”]+)?" + suffix
    if re.fullmatch(complete, value):
        return _intent("complete_admin_work_item", .99, args, explicit=True)
    if not _admin_ambiguous(text) and re.fullmatch(retry, value):
        return _intent("resume_admin_work_item", .99, args, explicit=True)
    if re.match(prefix + r"(?:mark|merk|complete|finish|close|voltooi|sluit|resume|retry|continue|hervat|herprobeer|probeer weer)\b", value):
        return _intent("clarify", .99, {"question": "I kept this item unchanged. Should I show its status, retry it, or mark it completed?"})
    return _intent("read_admin_work_item", .99, args)


def _validated_admin_semantics(text, subject, result):
    safe = _admin_plan(text, subject)
    if subject.get("ambiguous"):
        return safe
    kind = str(result.get("type") or "")
    writes = {"complete_admin_work_item": "done", "resume_admin_work_item": "resume"}
    if kind not in writes:
        return safe if kind == safe["type"] else _intent("read_admin_work_item", .8, {"work_item_id": subject["work_item_id"]})
    confidence = result.get("confidence", 0)
    if type(confidence) not in (int, float) or not math.isfinite(confidence) or confidence < .9:
        return safe
    meaning = result.get("administrative_meaning")
    if meaning is None:
        return safe  # Only the complete positive grammar may authorize fallback.
    if (not isinstance(meaning, dict) or set(meaning) != {"speech_act", "polarity", "conditional", "desired_state"}
            or meaning["speech_act"] != "request" or meaning["polarity"] != "affirmative"
            or meaning["conditional"] is not False or meaning["desired_state"] != writes[kind]):
        return _intent("read_admin_work_item", .9, {"work_item_id": subject["work_item_id"]})
    args = result.get("args") if isinstance(result.get("args"), dict) else {}
    if args.get("work_item_id", subject["work_item_id"]) != subject["work_item_id"]:
        return _intent("clarify", .99, {"question": "Which single existing work item do you mean?"})
    # Independent utterance/effect checks reject model-proposed contradictions.
    contradiction = re.search(r"\b(?:not|never|don't|dont|if|unless|when|until|before|after|once|provided|assuming|later|tomorrow|sodra|mits|nadat|voordat|nie|moenie|indien|tensy|wanneer|waiting|wait|pending|wag|wagtend)\b", text, re.I)
    request_shape = re.match(r"^(?:(?:please|asseblief)\s+)?(?:complete|finish|close|mark|resume|retry|continue|voltooi|sluit|merk|hervat|herprobeer|probeer|maak|handel|can you|could you|would you|kan jy|sal jy|wil jy|i want you to|i would like you to|ek wil hê)\b", text.strip(), re.I)
    unsafe = _admin_ambiguous(text) or request_shape is None
    if safe["type"] == kind and safe["explicit_owner_command"]:
        unsafe = False  # Full positive grammar proves English 'as' complement.
    effect_words = (r"\b(?:complete|finish|close|done|completed|finished|voltooi|sluit|klaar|afgehandel|afhandel)\b"
                    if kind == "complete_admin_work_item" else r"\b(?:resume|retry|continue|hervat|herprobeer|weer)\b")
    if contradiction or unsafe or not re.search(effect_words, text, re.I):
        return _intent("clarify", .99, {"question": "I kept the item unchanged. Do you want its status, a retry, or completion?"})
    return _intent(kind, .95, {"work_item_id": subject["work_item_id"]}, explicit=True)

def _llm_plan(text, context, policy, *, environ=None, http_open=None):
    source = environ or __import__("os").environ
    recent = [{"role": row.get("role"), "content": str(row.get("content") or "")[:500]} for row in (context.get("messages") or [])[-6:]]
    prompt = {
        "owner_text": text[:3000], "recent_context": recent, "allowed_intents": sorted(ALLOWED_INTENTS),
        "admin_target": _admin_subject(text, context),
        "administrative_meaning_contract": {
            "speech_act": "request, question, report, or conditional",
            "polarity": "affirmative or negative",
            "conditional": "boolean",
            "desired_state": "done, resume, read, or other",
            "instruction": "For an admin item include administrative_meaning with exactly these four fields. Interpret English/Afrikaans naturally. Preserve target; waiting is never done. An owner's status question/report is not a change request.",
        },
        "instruction": "For administrative work preserve the existing item; never create another item for its retry. Questions, negations, conditions and waiting states are not completion commands. Return JSON only: type, confidence 0-1, args object, risk_flags array, explicit_owner_command boolean. Never invent mission ids or authority.",
    }
    body = json.dumps({
        "model": policy["llm_model"], "temperature": 0,
        "messages": [
            {"role": "system", "content": "You classify private owner instructions for CHARLIE. Choose only allowed intents. Ask clarification when uncertain. Model output never grants authority."},
            {"role": "user", "content": json.dumps(prompt)},
        ],
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    request = urllib.request.Request(policy["llm_url"], data=body, headers={"Authorization": f"Bearer {source.get('OPENAI_API_KEY','')}", "Content-Type": "application/json"}, method="POST")
    try:
        with budgeted_urlopen(request, timeout=30, purpose="charlie_private_plan", environ=source, http_open=http_open) as response:
            parsed = json.loads(response.read().decode("utf-8"))
        result = json.loads(parsed["choices"][0]["message"]["content"])
    except Exception:
        return _deterministic_plan(text, context)
    intent_type = str(result.get("type") or "clarify")
    if intent_type not in ALLOWED_INTENTS:
        intent_type = "clarify"
    args = result.get("args") if isinstance(result.get("args"), dict) else {}
    admin = _admin_subject(text, context)
    if admin:
        return _validated_admin_semantics(text, admin, result)
    if intent_type in {"complete_admin_work_item", "resume_admin_work_item"}:
        return _intent("clarify", .99, {"question": "Which existing work item do you mean?"})
    if intent_type == "read_mission":
        exact_mission_id = extract_mission_id(text)
        if not exact_mission_id:
            return _intent("clarify", .5, {"question": "Which CORE mission do you want me to inspect? Send its complete mission ID."})
        args["mission_id"] = exact_mission_id
    # A classifier may identify an action, but only deterministic parsing of the
    # owner's exact text can establish explicit command authority.
    return _intent(intent_type, min(max(float(result.get("confidence") or 0), 0), 1), args, result.get("risk_flags") or [], False)


def _mission_id(text, context):
    value = extract_mission_id(text)
    if value:
        return value
    open_context = context.get("open_context") if isinstance(context.get("open_context"), dict) else {}
    subject = open_context.get("active_subject") if isinstance(open_context.get("active_subject"), dict) else {}
    return str(subject.get("mission_id") or open_context.get("mission_id") or "") if any(word in text.lower() for word in ("that mission", "it", "this one")) else ""


def _intent(intent_type, confidence, args=None, risk_flags=None, explicit=False):
    return {"type": intent_type, "confidence": confidence, "args": args or {}, "risk_flags": risk_flags or [], "explicit_owner_command": explicit}


def _protected_action(text):
    lower = str(text or "").lower()
    groups = (
        ("customer_send", ("send the quote", "send quote", "message the customer", "send to the customer")),
        ("public_post", ("publish the post", "post this ad", "boost the post", "publish this")),
        ("payment", ("take payment", "confirm payment", "mark as paid", "confirm deposit")),
        ("reservation", ("reserve the pigs", "reserve stock", "move stock")),
        ("lifecycle_write", ("mark the pig sold", "change lifecycle", "change purpose")),
        ("destructive_migration", ("delete production", "drop table", "destructive migration")),
        ("credential_access", ("show me the api key", "send me the password", "reveal the token")),
    )
    return next((risk for risk, phrases in groups if any(phrase in lower for phrase in phrases)), "")


def _farm_domain_question(lower):
    """Route broad farm questions to Herdmaster without spending a classifier call."""
    farm_terms = {"pig", "pigs", "herd", "sow", "sows", "boar", "boars", "gilt", "gilts", "piglet", "piglets", "weaner", "weaners", "grower", "growers", "finisher", "finishers", "litter", "litters", "wean", "pen", "pens", "breeding", "farm"}
    question_terms = {"how", "what", "which", "where", "when", "many", "count", "total", "status", "attention", "missing", "need", "doing", "have", "available"}
    words = set(re.findall(r"[a-z0-9]+", str(lower or "")))
    if words & {"sales", "orders", "customer", "marketing", "profit", "revenue"}:
        return False
    return bool(words & farm_terms) and bool(words & question_terms)
