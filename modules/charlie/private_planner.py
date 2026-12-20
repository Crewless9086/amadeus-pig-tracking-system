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
    "read_email_admin",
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
    admin_family = _admin_semantic_family(text, context or {}, deterministic) or _email_semantic_family(text, context or {})
    if not policy["llm_enabled"]:
        return _admin_clarification() if admin_family else deterministic
    if deterministic["confidence"] >= 0.92 and not admin_family:
        return deterministic
    llm = _llm_plan(text, context or {}, policy, environ=environ, http_open=http_open)
    return llm if llm.get("type") in ALLOWED_INTENTS else (_admin_clarification() if admin_family else deterministic)


def _email_semantic_family(text, context):
    active = (context.get("open_context") or {}).get("active_subject") or {}
    return bool(re.search(r"\b(?:gmail|email|emails|inbox|mailbox|e-pos|posbus)\b", text, re.I)
        or (active.get("type") == "email_admin" and re.search(r"\b(?:status|reply|replies|waiting|urgent|summary|opsomming|antwoord)\b", text, re.I)))


def _email_read_intent(text, result):
    from modules.charlie.gmail_client import MAILBOX
    confidence = result.get("confidence")
    addresses = re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", text)
    if (result.get("type") != "read_email_admin" or type(confidence) not in (int, float)
            or not math.isfinite(confidence) or not .96 <= confidence <= 1
            or any(address.casefold() != MAILBOX for address in addresses)
            or result.get("risk_flags")):
        return _intent("clarify", .99, {"question": "I can read CHARLIE's retained Gmail Admin findings for charlnieuwendyk@gmail.com. Sending or changing mail is not enabled. What would you like me to check?"})
    return _intent("read_email_admin", confidence, {}, [], False)


def _admin_semantic_family(text, context, deterministic=None):
    """Select the semantic boundary; this routing grants no action authority."""
    candidate = deterministic if deterministic is not None else _deterministic_plan(text, context)
    if _admin_subject(text, context) or "admin_work" in candidate["type"]:
        return True
    if re.search(r"\bPR(?=\b|#|\d)|(?<!\w)#[0-9]+|github\.com/[^\s]+/pull/", text, re.I):
        return True
    return bool(re.search(r"\b(?:review|check|audit|inspect|assess|hersien|kontroleer|ondersoek)\b", text, re.I)
        and re.search(r"\bPR(?=\b|#|\d)|(?<!\w)#|https?://|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text, re.I))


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


def _release_review_target_matches(text, *, require_pr=False, expected_number=1498):
    """Consume complete target tokens; never accept a matching substring."""
    from urllib.parse import urlsplit
    repository = "crewless9086/amadeus-pig-tracking-system"
    numbers = []
    urls = re.findall(r"https?://[^\s<>`\"]+", text, re.I)
    remainder = text
    punctuation = ".,;:!?)}]"
    for raw in urls:
        try:
            url = urlsplit(raw.rstrip(punctuation))
            port = url.port
        except ValueError:
            return False
        path = url.path.rstrip("/").lower()
        expected = "/" + repository + "/pull/" + str(expected_number)
        api_expected = "/repos/" + repository + "/pulls/" + str(expected_number)
        if (url.username or url.password or port not in (None, 443)
                or not ((url.hostname == "github.com" and path in (expected, expected + "/files"))
                        or (url.hostname == "api.github.com" and path == api_expected))):
            return False
        numbers.append(str(expected_number))
        remainder = remainder.replace(raw, "")
    # A PR marker owns its entire following token, including malformed suffixes.
    for marker in re.finditer(r"\bPR(?=\b|#|\d)", remainder, re.I):
        token = re.match(r"\s*#?\s*([^\s]*)", remainder[marker.end():]).group(1).rstrip(punctuation)
        if not re.fullmatch(r"[0-9]+", token):
            return False
        numbers.append(token)
    for marker in re.finditer(r"(?<!\w)#([^\s]*)", remainder):
        token = marker.group(1).rstrip(punctuation)
        if not re.fullmatch(r"[0-9]+", token):
            return False
        numbers.append(token)
    # Consume the complete relative repository/path/hash rather than just owner/repo.
    for match in re.finditer(r"(?<![\w./])([A-Za-z0-9_.-]+/[^\s<>`\"]+)", remainder):
        token = match.group(1).rstrip(punctuation).lower()
        path, separator, number = token.partition("#")
        if separator:
            if not re.fullmatch(r"[0-9]+", number):
                return False
            numbers.append(number)
        if path == repository:
            continue
        relative = re.fullmatch(re.escape(repository) + r"/pull/([0-9]+)(?:/files)?", path)
        if not relative:
            return False
        numbers.append(relative.group(1))
    return (not require_pr or bool(numbers)) and all(number == str(expected_number) for number in numbers)


def _admin_plan(text, subject):
    if subject.get("ambiguous"):
        return _intent("clarify", .99, {"question": "Which single complete AWI ID should I act on?"})
    args = {"work_item_id": subject["work_item_id"]}
    if not _release_review_target_matches(text):
        return _admin_clarification()
    value = text.strip().lower()
    # 'as' is a completion complement in English, not an Afrikaans condition;
    # accept it ONLY in the complete positive grammar below, never by prefix.
    target = re.escape(subject["work_item_id"].lower()) if subject["reference"] == "explicit" else r"(?:it|this task|that task|this item|dit|hierdie taak|daardie taak)"
    polite_question = bool(re.match(r"^(?:please\s+|asseblief\s+)?(?:can you|could you|would you|kan jy|sal jy|wil jy)\b", value))
    prefix = r"(?:(?:please|asseblief)\s+)?(?:(?:can you|could you|would you|kan jy|sal jy|wil jy)\s+(?:(?:please|asseblief)\s+)?)?"
    suffix = r"(?:\s+(?:please|asseblief))?" + (r"[.!?]?" if polite_question else r"[.!]?")
    complete = prefix + r"(?:(?:complete|finish(?: up| off)?|close|voltooi|sluit)\s+" + target + r"|(?:mark|merk)\s+" + target + r"\s+(?:(?:as|als)\s+)?(?:done|complete|completed|finished|klaar|voltooi|afgehandel)|maak\s+" + target + r"\s+(?:klaar|af))" + suffix
    retry = prefix + r"(?:resume|retry|continue|hervat|herprobeer|probeer weer)\s+" + target + r"(?:\s+(?:review|check|audit|hersien|kontroleer)\s+[^?\"“”]+)?" + suffix
    af_complete = prefix + target + r"\s+(?:voltooi|klaarmaak|afhandel|sluit)" + suffix
    if re.fullmatch(complete, value) or (polite_question and re.fullmatch(af_complete, value)):
        return _intent("complete_admin_work_item", .99, args, explicit=True)
    coordinated = re.search(r"\b(?:or|and|of|en)\b", value)
    af_retry = prefix + target + r"\s+(?:weer probeer|hervat|herprobeer)" + suffix
    if not coordinated and not _admin_ambiguous(text.rstrip("? ") if polite_question else text) and (re.fullmatch(retry, value) or (polite_question and re.fullmatch(af_retry, value))):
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
    confidence = result.get("confidence", 0)
    if type(confidence) not in (int, float) or not math.isfinite(confidence) or not .9 <= confidence <= 1:
        return _admin_clarification()
    if kind not in writes:
        return _intent("read_admin_work_item", confidence, {"work_item_id": subject["work_item_id"]}) if kind == safe["type"] and kind == "read_admin_work_item" else _admin_clarification()
    meaning = result.get("administrative_meaning")
    if meaning is None:
        return _admin_clarification()
    if (not isinstance(meaning, dict) or set(meaning) != {"speech_act", "polarity", "conditional", "desired_state"}
            or meaning["speech_act"] != "request" or meaning["polarity"] != "affirmative"
            or meaning["conditional"] is not False or meaning["desired_state"] != writes[kind]):
        return _intent("read_admin_work_item", .9, {"work_item_id": subject["work_item_id"]})
    args = result.get("args") if isinstance(result.get("args"), dict) else {}
    if args.get("work_item_id", subject["work_item_id"]) != subject["work_item_id"]:
        return _intent("clarify", .99, {"question": "Which single existing work item do you mean?"})
    # The source-bound whole command independently fixes BOTH action and target.
    # Model meaning may explain or clarify a request, never substitute another
    # effect based on an embedded noun/status question/completion word.
    if safe["type"] != kind or not safe["explicit_owner_command"]:
        return _admin_clarification()
    return safe


def _admin_clarification():
    return _intent("clarify", .5, {"question": "I kept your work unchanged. Could you clarify what you want me to record, show, or do with the existing item?"})


def _validated_initial_admin_semantics(text, result):
    """Semantic request, source-bound content, closed worker and protected scope."""
    kind = result.get("type")
    confidence = result.get("confidence")
    if (type(confidence) not in (int, float) or not math.isfinite(confidence) or not .9 <= confidence <= 1
            or result.get("risk_flags") or _protected_action(text)):
        return _admin_clarification()
    args = result.get("args") if isinstance(result.get("args"), dict) else {}
    if args.get("worker_type") == "github_pr_scope_read":
        return _validated_typed_pr_semantics(text, result)
    if args.get("worker_type") == "core_engineering_task":
        return _validated_typed_core_semantics(text, result)
    if kind == "read_admin_work_items":
        closed = args.get("include_closed", False)
        return _intent(kind, confidence, {"include_closed": closed}) if type(closed) is bool else _admin_clarification()
    meaning = result.get("administrative_meaning")
    if (kind != "create_admin_work_item" or not isinstance(meaning, dict)
            or set(meaning) != {"speech_act", "polarity", "conditional", "desired_state"}
            or meaning != {"speech_act": "request", "polarity": "affirmative", "conditional": False, "desired_state": "create"}
            or meaning.get("conditional") is not False or _admin_ambiguous(text.rstrip("? "))):
        return _admin_clarification()
    worker = args.get("worker_type", "")
    source_plan = _deterministic_plan(text, {})
    if source_plan["args"].get("worker_type") and worker != source_plan["args"]["worker_type"]:
        return _admin_clarification()
    if worker not in ("", "release_pr_scope_review"):
        return _admin_clarification()
    if worker:
        # Independently bind a direct review request, not an embedded status
        # question/report or an alternative action suggested by the classifier.
        request_prefix = r"(?:(?:please|asseblief)\s+)?(?:(?:can you|could you|would you|kan jy|sal jy|wil jy)\s+(?:(?:please|asseblief)\s+)?)?"
        direct = re.match(request_prefix + r"(?:review|check|audit|inspect|assess|hersien|kontroleer|ondersoek)\b", text, re.I)
        af_direct = re.fullmatch(request_prefix + r"PR\s*#?\s*1498\s+(?:hersien|kontroleer|ondersoek)(?:\s+asseblief)?[.!?]?", text, re.I)
        if not (direct or af_direct):
            return _admin_clarification()
        if re.search(r"\b(?:or|of)\b", text, re.I):
            return _admin_clarification()
        if not _release_review_target_matches(text, require_pr=True):
            return _admin_clarification()
    elif _deterministic_plan(text, {})["type"] != "create_admin_work_item":
        return _admin_clarification()
    return _intent(kind, confidence, {"title": "Review PR #1498 against CHARLIE Render Release 1" if worker else text[:500],
        "details": text[:4000], "worker_type": worker}, explicit=True)


def _validated_typed_pr_semantics(text, result):
    """Semantic request first; source target and protected-effect checks remain deterministic."""
    args = result.get("args") if isinstance(result.get("args"), dict) else {}
    confidence = result.get("confidence")
    if (result.get("type") != "create_admin_work_item"
            or type(confidence) not in (int, float) or not math.isfinite(confidence)
            or not .96 <= confidence <= 1 or result.get("risk_flags")
            or result.get("explicit_owner_command") is not True
            or result.get("administrative_meaning") != {"speech_act": "request", "polarity": "affirmative",
                "conditional": False, "desired_state": "create"}
            or result["administrative_meaning"].get("conditional") is not False
            or set(args) != {"worker_type", "repository", "pull_request_number"}
            or args.get("worker_type") != "github_pr_scope_read"
            or args.get("repository") != "Crewless9086/amadeus-pig-tracking-system"
            or type(args.get("pull_request_number")) is not int
            or not 1 <= args["pull_request_number"] <= 2147483647
            or _protected_action(text) or _admin_ambiguous(text.rstrip("? "))
            or re.match(r"^(?:is|was|has|have|did|het)\b", text.strip(), re.I)
            or re.match(r"^(?:PR\s*#?\s*[0-9]+|#[0-9]+)\s+(?:is|was|looks|seems|lyk|het)\b", text.strip(), re.I)
            or not _release_review_target_matches(text, require_pr=True, expected_number=args["pull_request_number"])):
        return _admin_clarification()
    return _intent("create_admin_work_item", confidence, {
        "worker_type": "github_pr_scope_read", "repository": args["repository"],
        "pull_request_number": args["pull_request_number"],
        "title": f"Read PR #{args['pull_request_number']} metadata and changed-file scope",
        "details": text[:4000]}, explicit=True)


ADMINISTRATIVE_OUTPUT_CONTRACT = {
    "version": "charlie_admin_semantic_output_v2",
    "envelope": {"type": "one allowed intent", "confidence": "finite JSON number 0..1; uncertain means clarify",
        "args": "object conforming to the selected intent below", "risk_flags": "array; never hide a protected effect",
        "explicit_owner_command": "advisory only; backend independently validates owner, source, target and effect"},
    "administrative_meaning": {"required_for": ["create_admin_work_item", "complete_admin_work_item", "resume_admin_work_item"],
        "exact_fields": {"speech_act": "request|question|report|conditional", "polarity": "affirmative|negative",
            "conditional": "JSON boolean", "desired_state": "create|done|resume|read|other"}},
    "intents": {
        "create_admin_work_item": {"args": {"worker_type": "empty for a retained commitment; release_pr_scope_review for legacy1498; github_pr_scope_read for the typed readonly review below"},
            "meaning": "desired_state=create; a genuine affirmative unconditional owner request",
            "source_content": "Backend derives title/details from owner_text and the fixed review title; proposed title/details never replace the source."},
        "read_admin_work_items": {"args": {"include_closed": "JSON boolean: true for completed/all work, otherwise false"}},
        "read_admin_work_item": {"args": {"work_item_id": "copy the one exact admin_target.work_item_id; never invent or select a different item"}},
        "complete_admin_work_item": {"args": {"work_item_id": "copy exact admin_target.work_item_id"}, "meaning": "desired_state=done; affirmative unconditional completion request, never a question/report/waiting state"},
        "resume_admin_work_item": {"args": {"work_item_id": "copy exact admin_target.work_item_id"}, "meaning": "desired_state=resume; affirmative unconditional same-item retry request"}},
    "closed_readonly_review": {"repository": "Crewless9086/amadeus-pig-tracking-system", "pull_request_number": 1498,
        "worker_type": "release_pr_scope_review", "selection": "Initial owner request to review/check/audit this exact PR without an existing AWI: create_admin_work_item with this worker_type, not investigate or generic tracking.",
        "limits": "File-scope review only. No merge, deploy, migration, permission, customer, money or farm action. Conflicting/malformed target references require clarification."},
    "typed_readonly_review": {"worker_type": "github_pr_scope_read",
        "args_exact_fields": {"worker_type": "github_pr_scope_read", "repository": "Crewless9086/amadeus-pig-tracking-system",
            "pull_request_number": "positive JSON integer copied from the exact single source target"},
        "selection": "A genuine unconditional natural English/Afrikaans request to read PR metadata/changed files. Confidence at least .96, explicit_owner_command true, no risk flags; uncertain/question-as-status/negated/conditional/conflicting target means clarify.",
        "limits": "Read-only metadata, not release readiness. Never supply policy, goal, binding, descriptor, command, lease or approval IDs; backend resolves current owner-bound policy and goal. No arbitrary repository or effects."},
    "retained_item_rule": "If admin_target identifies an existing AWI, use its read/complete/resume intent. Never create a replacement for a retry or status request. Ambiguous target: clarify.",
    "callback_rule": "Do not invent expected_version, receipt, lease, owner binding or callback data; versioned retry-card identity is enforced by the existing backend callback path.",
    "uncertainty": "Return clarify with args.question for unavailable, uncertain, negated, conditional or contradictory action meaning; no alternative authority."}


def _llm_plan(text, context, policy, *, environ=None, http_open=None):
    source = environ or __import__("os").environ
    recent = [{"role": row.get("role"), "content": str(row.get("content") or "")[:500]} for row in (context.get("messages") or [])[-6:]]
    prompt = {
        "owner_text": text[:3000], "recent_context": recent, "allowed_intents": sorted(ALLOWED_INTENTS),
        "admin_target": _admin_subject(text, context),
        "administrative_output_contract": ADMINISTRATIVE_OUTPUT_CONTRACT,
        "typed_engineering_contract": {"worker_type": "core_engineering_task", "source": "Natural affirmative owner engineering request; copy exact owner instructions. Backend reloads current canonical goal constraints for paths, acceptance and cost; never invent those facts. An explicit source JSON task remains optional.",
            "args": {"worker_type": "core_engineering_task", "instructions": "Copy exact owner_text. Backend derives qualified paths/criteria/cost from the current canonical goal. Optional exact source JSON may instead supply arguments with its six typed fields."},
            "limits": "Engineering preparation only; no merge/deploy/protected authority. Missing source details require a retained commitment or clarification."},
        "email_output_contract": {"intent": "read_email_admin", "args": {},
            "scope": "Read retained Admin findings/coverage/urgent or waiting threads for charlnieuwendyk@gmail.com. Use this for an email brief or inbox status, not generic investigate or PR review.",
            "limits": "No arbitrary mailbox/query, no other account, no send/draft/mark read/archive/delete/labels. Those requests require clarification; do not substitute a read for a requested write."},
        "administrative_meaning_contract": {
            "speech_act": "request, question, report, or conditional",
            "polarity": "affirmative or negative",
            "conditional": "boolean",
            "desired_state": "create, done, resume, read, or other",
            "instruction": "For initial work creation or an admin item include administrative_meaning with exactly these four fields. Interpret English/Afrikaans naturally. Preserve target; waiting is never done. An owner's status question/report is not a change request.",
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
        fallback = _deterministic_plan(text, context)
        return _admin_clarification() if (_admin_semantic_family(text, context, fallback) or _email_semantic_family(text, context)) else fallback
    if not isinstance(result, dict):
        return _admin_clarification()
    intent_type = str(result.get("type") or "clarify")
    if intent_type not in ALLOWED_INTENTS:
        intent_type = "clarify"
    args = result.get("args") if isinstance(result.get("args"), dict) else {}
    admin = _admin_subject(text, context)
    if admin:
        return _validated_admin_semantics(text, admin, result)
    if intent_type == "read_email_admin" or _email_semantic_family(text, context):
        return _email_read_intent(text, result)
    if intent_type in {"create_admin_work_item", "read_admin_work_items"}:
        return _validated_initial_admin_semantics(text, result)
    if _admin_semantic_family(text, context) and "admin_work" not in intent_type:
        return _admin_clarification()
    if intent_type in {"complete_admin_work_item", "resume_admin_work_item", "read_admin_work_item"}:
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



def _validated_typed_core_semantics(text, result):
    """Natural request semantics plus exact source fields; backend grants no authority here."""
    args = result.get("args") if isinstance(result.get("args"), dict) else {}
    confidence = result.get("confidence")
    if (result.get("type") != "create_admin_work_item" or type(confidence) not in (int, float)
            or not math.isfinite(confidence) or not .96 <= confidence <= 1 or result.get("risk_flags")
            or result.get("explicit_owner_command") is not True
            or result.get("administrative_meaning") != {"speech_act": "request", "polarity": "affirmative", "conditional": False, "desired_state": "create"}
            or args.get("worker_type") != "core_engineering_task"
            or not ((set(args) == {"worker_type", "instructions"} and isinstance(args.get("instructions"), str))
                or (set(args) == {"worker_type", "arguments"} and isinstance(args.get("arguments"), dict)))
            or _protected_action(text) or _admin_ambiguous(text.rstrip("? "))):
        return _admin_clarification()
    if args.get("instructions") == text:
        direct = re.match(r"^(?:(?:please|asseblief)\s+)?(?:(?:can you|could you|would you|kan jy|sal jy)\s+(?:(?:please|asseblief)\s+)?)?(?:implement|build|create|prepare|run|do|fix|repair|investigate|work|get|maak|bou|herstel|ontwikkel)\b", text.strip(), re.I)
        if not direct:
            return _admin_clarification()
        return _intent("create_admin_work_item", confidence, {"worker_type": "core_engineering_task", "instructions": text, "title": text[:500], "details": text[:4000]}, explicit=True)
    if "arguments" not in args:
        return _admin_clarification()
    try:
        from modules.charlie.executive_store import _ceo_source_core_arguments
        source = _ceo_source_core_arguments(text)
        if source != args["arguments"]:
            raise ValueError("core_source_fields_required")
    except (ValueError, KeyError, TypeError):
        return _admin_clarification()
    return _intent("create_admin_work_item", confidence, {"worker_type": "core_engineering_task", "arguments": source,
        "title": str(source.get("title") or "")[:500], "details": text[:4000]}, explicit=True)
