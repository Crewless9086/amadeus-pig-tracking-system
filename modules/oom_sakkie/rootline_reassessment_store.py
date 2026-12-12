"""Append-only persistence for ROOTLINE reassessment notification state."""
from __future__ import annotations
from modules.oom_sakkie.bounded_postgres_read import connect_bounded_read

EVENT_SOURCE = "oom_sakkie_rootline_reassessment"


def rootline_reassessment_state_store(action, identity, payload):
    if action in {"load_delivered", "load_identity", "load_unresolved"}:
        return _load(action, identity, payload=payload)
    from modules.sales.sam_live_stock_launch_control import build_sam_live_stock_review_event, record_sam_live_stock_review_event
    event_payload = dict(payload or {})
    event_id = identity if action == "claim_pending" else f"{identity}-{action.upper()}"
    event = build_sam_live_stock_review_event({"conversation_id": identity}, {}, {},
        {"score": 0, "safe_to_send": False, "recommended_action": "rootline_reassessment"}, event_source=EVENT_SOURCE)
    event["review_event_id"] = event_id
    event["chatwoot_conversation_id"] = identity
    event["review_json"] = {"rootline_reassessment": {**event_payload, "identity": identity, "event_id": event_id}}
    event["decision_json"] = {}; event["facts_json"] = {}
    event["customer_message_excerpt"] = ""; event["sam_reply_excerpt"] = ""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    result, status = record_sam_live_stock_review_event(event,
        connect_factory=lambda: connect_bounded_rootline_postgres(read_only=False))
    return {**result, "success": status < 400 and result.get("success") is True,
            "created": result.get("created", status < 300)}


def _load(action, identity, *, payload=None):
    with connect_bounded_read() as connection:
        with connection.cursor() as cursor:
            if action == "load_unresolved":
                owner, chat = identity.split("|", 1)
                if payload is not None:
                    if (not isinstance(payload, dict) or set(payload) != {"scope", "operating_date"}
                            or payload.get("scope") != "operating_day"):
                        raise RuntimeError("rootline_unresolved_delivery_scope_invalid")
                    return _load_scoped_unresolved(cursor, owner, chat, payload["operating_date"])
                return _load_unresolved(cursor, owner, chat)
            if action == "load_identity":
                if payload is not None:
                    rows = _load_expected_identity_history(cursor, identity, payload)
                else:
                    cursor.execute("""select review_json->'rootline_reassessment'
                        from public.sam_live_stock_conversation_review_events
                        where event_source=%s and chatwoot_conversation_id=%s
                          and review_json->'rootline_reassessment'->>'identity'=%s
                        order by created_at desc,review_event_id desc limit 10""", (EVENT_SOURCE, identity, identity))
                    rows = cursor.fetchall()
                if not rows:
                    return None
                latest = dict(rows[0][0] or {})
                if not str(latest.get("operating_date") or ""):
                    dated = next((dict(row[0] or {}) for row in rows
                        if str((row[0] or {}).get("operating_date") or "")), None)
                    if dated:
                        latest["operating_date"] = dated["operating_date"]
                return latest
            else:
                owner, chat = identity.split("|", 1)
                # Keep the fixed source literal visible to generic partial-index plans.
                # Filter the same recipient/delivery predicates before ordering.
                # No age or intermediate row limit: observations cannot hide
                # the last confirmed delivery; exact tie ordering is unchanged.
                cursor.execute("""select review_json->'rootline_reassessment'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                      and event_source='oom_sakkie_rootline_reassessment'
                      and review_json->'rootline_reassessment'->>'owner_user_id'=%s
                      and review_json->'rootline_reassessment'->>'chat_id'=%s
                      and review_json->'rootline_reassessment'->>'delivery_state'='delivered'
                    order by created_at desc,review_event_id desc limit 1""",
                    (EVENT_SOURCE, owner, chat))
                rows = cursor.fetchall()
                if not rows:
                    return None
                delivered = dict(rows[0][0] or {})
                predecessor = delivered.get("identity")
                if not isinstance(predecessor, str) or not predecessor.strip():
                    return delivered  # Unknown latest binding never selects an older success.
                # Canonical per-action identities bound the packet history. Keep
                # the existing 20-row merge ceiling, now scoped to this packet.
                cursor.execute("""select review_json->'rootline_reassessment'
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s and chatwoot_conversation_id=%s
                      and review_json->'rootline_reassessment'->>'identity'=%s
                      and review_json->'rootline_reassessment'->>'owner_user_id'=%s
                      and review_json->'rootline_reassessment'->>'chat_id'=%s
                    order by created_at desc,review_event_id desc limit 20""",
                    (EVENT_SOURCE, predecessor, predecessor, owner, chat))
                same_identity = [dict(row[0] or {}) for row in cursor.fetchall()
                    if isinstance(row[0], dict) and row[0].get("identity") == predecessor
                    and str(row[0].get("owner_user_id") or "") == owner
                    and str(row[0].get("chat_id") or "") == chat]
                merged = _merge_missing(delivered, same_identity)
                # Pending/ambiguous packet metadata may restore answer fields,
                # never provider proof missing from the selected delivered row.
                for field in ("delivery_state", "provider_message_id", "provider_timestamp"):
                    if field in delivered:
                        merged[field] = delivered[field]
                    else:
                        merged.pop(field, None)
                return merged


def _merge_missing(latest, history):
    merged = dict(latest or {})
    for prior in history:
        for key, value in dict(prior or {}).items():
            if key not in merged or merged.get(key) in (None, "", [], {}):
                merged[key] = value
    return merged


# Keep the existing source/time scan and indexed exact-conversation read. There
# is no intermediate history cutoff: newer observations or another packet's
# confirmation cannot hide an old unresolved send. The limit is an overflow
# sentinel, never permission to treat a partial result as complete.
_UNRESOLVED_LIMIT = 100
_UNRESOLVED_SQL = """with pending as materialized (
    select review_json->'rootline_reassessment' as body,
           chatwoot_conversation_id,created_at,review_event_id
    from public.sam_live_stock_conversation_review_events
    where event_source=%s and event_source='oom_sakkie_rootline_reassessment'
      and review_json->'rootline_reassessment'->>'delivery_state' in ('pending','ambiguous')
)
select pending.body,pending.chatwoot_conversation_id
from pending
where pending.body->>'owner_user_id'=%s and pending.body->>'chat_id'=%s
  and not exists (
      select 1 from public.sam_live_stock_conversation_review_events confirmed
      where confirmed.chatwoot_conversation_id=pending.chatwoot_conversation_id
        and confirmed.event_source=%s
        and confirmed.review_json->'rootline_reassessment'->>'identity'=pending.body->>'identity'
        and confirmed.review_json->'rootline_reassessment'->>'owner_user_id'=%s
        and confirmed.review_json->'rootline_reassessment'->>'chat_id'=%s
        and confirmed.review_json->'rootline_reassessment'->>'delivery_state'='delivered'
        and jsonb_typeof(confirmed.review_json->'rootline_reassessment'->'provider_message_id')='string'
        and confirmed.review_json->'rootline_reassessment'->>'provider_message_id'<>''
        and (coalesce(pending.body->>'operating_date','')=''
             or coalesce(confirmed.review_json->'rootline_reassessment'->>'operating_date','')=''
             or confirmed.review_json->'rootline_reassessment'->>'operating_date'=pending.body->>'operating_date')
  )
order by pending.created_at desc,pending.review_event_id desc limit %s"""


def _load_unresolved(cursor, owner, chat):
    cursor.execute(_UNRESOLVED_SQL,
        (EVENT_SOURCE, owner, chat, EVENT_SOURCE, owner, chat, _UNRESOLVED_LIMIT + 1))
    rows = cursor.fetchall()
    return _reduce_unresolved_rows(rows, owner, chat)


def _reduce_unresolved_rows(rows, owner, chat):
    if len(rows) > _UNRESOLVED_LIMIT:
        raise RuntimeError("rootline_unresolved_delivery_inventory_exceeded")
    grouped = {}
    for body, conversation in rows:
        if (not isinstance(body, dict) or not isinstance(body.get("identity"), str)
                or not body["identity"] or body["identity"] != conversation
                or str(body.get("owner_user_id") or "") != owner
                or str(body.get("chat_id") or "") != chat
                or body.get("delivery_state") not in {"pending", "ambiguous"}):
            raise RuntimeError("rootline_unresolved_delivery_inventory_unbound")
        grouped.setdefault(body["identity"], []).append(body)
    packets = []
    for history in grouped.values():
        dates = {str(row.get("operating_date")) for row in history if row.get("operating_date")}
        if len(dates) > 1:
            raise RuntimeError("rootline_unresolved_delivery_date_conflict")
        packet = _merge_missing(history[0], history[1:])
        if any(row.get("delivery_state") == "ambiguous" for row in history):
            packet["delivery_state"] = "ambiguous"
        # Unconfirmed rows never become provider proof through enrichment.
        packet.pop("provider_message_id", None)
        packet.pop("provider_timestamp", None)
        packets.append(packet)
    return {"complete": True, "packets": packets}


# Operating-day relevance is a read projection, never retirement or delivery proof.
from collections import defaultdict
from datetime import date, datetime
from hashlib import sha256
import json
import re

_SCOPE_RESULT = re.compile(r"ROOTLINE-RESULT-([0-9]{8})-([A-F0-9]{16})\Z")
_SCOPE_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_SCOPE_LEGACY_ID = re.compile(r"OOM-ROOTLINE-REASSESS-[A-F0-9]{24}\Z")


def _scope_day(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("operating_date_invalid")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("operating_date_invalid")
    return value


def _scope_text(value):
    # PostgreSQL ->> scalar coercion relevant to existing equality predicates.
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _scope_result_day(body):
    value = body.get("result_id")
    if value in (None, ""):
        return None
    matched = _SCOPE_RESULT.fullmatch(value) if isinstance(value, str) else None
    if matched is None:
        return None
    stamp, generation = matched.groups()
    selected = _scope_day(f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}")
    return selected, generation


def _scope_pending_anchor(body, identity, owner, chat, event_id):
    """Source-proven pending packet contracts; a date field alone is not proof."""
    material = body.get("material_digest")
    if (not isinstance(material, str) or _SCOPE_HEX64.fullmatch(material) is None
            or body.get("delivery_state") != "pending"
            or not isinstance(body.get("answer"), str) or not body["answer"]
            or body.get("event_id") != identity or event_id != identity):
        return None
    explicit = body.get("operating_date")
    selected = _scope_day(explicit) if explicit not in (None, "") else None
    if body.get("contract_version") == "oom_sakkie_rootline_daily_presentation.v1":
        if (selected and identity == f"OOM-ROOTLINE-DAILY-{owner}-{selected.replace('-', '')}"
                and type(body.get("attempt_count")) is int and body["attempt_count"] == 1
                and body.get("result_id") in (None, "") and body.get("evidence_generation") in (None, "")):
            return selected, "canonical_daily_identity"
        return None
    proof = _scope_result_day(body)
    if proof is None or body.get("evidence_generation") != proof[1] or selected not in (None, proof[0]):
        return None
    selected = selected or proof[0]
    def identity_for(parts):
        return "OOM-ROOTLINE-REASSESS-" + sha256("|".join(parts).encode()).hexdigest()[:24].upper()
    choices = {identity_for((owner, chat, material)): "legacy_result_id_and_generation"}
    if explicit not in (None, ""):
        choices[identity_for((owner, chat, selected, material))] = "canonical_dated_material_identity"
        choices[identity_for((owner, chat, selected, material, body["result_id"], body["evidence_generation"]))] = "canonical_dated_result_identity"
        schedule = body.get("owner_schedule_fingerprint")
        predecessor = body.get("confirmed_predecessor_identity")
        if (body.get("owner_schedule_version") == "rootline_owner_schedule.v1"
                and isinstance(body.get("owner_plan_fingerprint_version"), str)
                and body.get("owner_plan_fingerprint_version") in (
                    "rootline_owner_plan_semantics.v4", "rootline_owner_plan_semantics.v5")
                and body.get("language") in {"en", "af"}
                and body.get("notification_kind") in {"plan", "control_incident", "control_recovery"}
                and body.get("control_check_state") in {"confirmed", "unconfirmed", "unknown"}
                and isinstance(schedule, str) and _SCOPE_HEX64.fullmatch(schedule)
                and isinstance(predecessor, str)):
            choices[identity_for(("notice105", owner, chat, selected, body["language"],
                body["notification_kind"], schedule, body["control_check_state"], predecessor))] = "canonical_notice105_identity"
    kind = choices.get(identity)
    return (selected, kind) if kind else None


def _scope_original_closes(pending, confirmed):
    """Exact original anti-join semantics, including legacy empty date."""
    left, right = pending[3], confirmed[3]
    left_date, right_date = _scope_text(left.get("operating_date")) or "", _scope_text(right.get("operating_date")) or ""
    return (pending[2] == confirmed[2]
        and _scope_text(left.get("identity")) == _scope_text(right.get("identity"))
        and _scope_text(left.get("owner_user_id")) == _scope_text(right.get("owner_user_id"))
        and _scope_text(left.get("chat_id")) == _scope_text(right.get("chat_id"))
        and right.get("delivery_state") == "delivered"
        and isinstance(right.get("provider_message_id"), str) and bool(right["provider_message_id"])
        and (not left_date or not right_date or left_date == right_date))


def _classify_delivery_history(rows, *, owner, chat, operating_date, complete, limit=100):
    """Classify relevance without changing delivery state or original packet bytes.

    100 remains the delivery-row guard, after complete relevance classification.
    Missing/malformed/scope conflicts raise or remain relevant unknown.
    """
    selected_date = _scope_day(operating_date)
    if complete is not True or type(limit) is not int or limit != 100:
        raise ValueError("complete_history_and_unchanged_limit_required")
    original_digest = sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    groups = defaultdict(list)
    seen_events = set()
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 4:
            raise ValueError("history_envelope_invalid")
        event_id, created_at, conversation, body = row
        if not isinstance(body, dict) or not isinstance(body.get("identity"), str) or not body["identity"]:
            raise ValueError("history_identity_unbound")
        identity = body["identity"]
        if (conversation != identity or body.get("owner_user_id") != owner
                or body.get("chat_id") != chat
                or not isinstance(event_id, str) or not event_id or event_id in seen_events
                or body.get("event_id") != event_id):
            raise ValueError("history_identity_unbound")
        stamp = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("history_timestamp_unbound")
        seen_events.add(event_id)
        groups[identity].append(row)
    relevant = []
    diagnostics = []
    global_unresolved = []
    for identity, history in groups.items():
        history = sorted(history, key=lambda r: (datetime.fromisoformat(r[1].replace("Z", "+00:00")), r[0]), reverse=True)
        pending = [r for r in history if r[3].get("delivery_state") in {"pending", "ambiguous"}]
        unresolved = [r for r in pending if not any(_scope_original_closes(r, proof) for proof in history)]
        if not pending:
            continue
        global_unresolved.extend(unresolved)
        reasons = []
        dates = set()
        provenance = []
        material = {r[3].get("material_digest") for r in history if isinstance(r[3].get("material_digest"), str) and r[3].get("material_digest")}
        if len(material) > 1:
            reasons.append("same_identity_material_conflict")
        if any(not isinstance(r[3].get("material_digest"), str) or _SCOPE_HEX64.fullmatch(r[3]["material_digest"]) is None for r in history):
            reasons.append("same_identity_material_unbound")
        for field in ("result_id", "evidence_generation"):
            nonempty = [r[3].get(field) for r in history if r[3].get(field) not in (None, "")]
            if any(not isinstance(value, str) for value in nonempty) or len({str(value) for value in nonempty}) > 1:
                reasons.append("same_identity_" + field + "_conflict")
        anchors = []
        undated = []
        for row in history:
            event_id, _, _, body = row
            if body.get("delivery_state") not in {"pending", "ambiguous", "delivered", "failed"}:
                reasons.append("same_identity_unknown_delivery_state")
            explicit = body.get("operating_date")
            if explicit not in (None, ""):
                try:
                    actual = _scope_day(explicit)
                    dates.add(actual)
                    provenance.append({"event_id": event_id, "kind": "explicit_operating_date", "date": actual})
                except (ValueError, TypeError):
                    reasons.append("malformed_operating_date")
            else:
                undated.append(row)
            try:
                proof = _scope_result_day(body)
            except (ValueError, TypeError):
                proof = None
                reasons.append("malformed_result_calendar_date")
            if proof is not None:
                dates.add(proof[0])
                if body.get("evidence_generation") not in (None, "", proof[1]):
                    reasons.append("result_generation_conflict")
            elif body.get("result_id") not in (None, "") and explicit in (None, ""):
                reasons.append("undated_result_contract_unproven")
            if body.get("delivery_state") == "pending" and event_id == identity:
                try:
                    anchor = _scope_pending_anchor(body, identity, owner, chat, event_id)
                except (ValueError, TypeError):
                    anchor = None
                if anchor:
                    anchors.append(anchor[0])
                    dates.add(anchor[0])
                    provenance.append({"event_id": event_id, "kind": anchor[1], "date": anchor[0],
                        "contract_source": "184b1ece71306c2286f9fe4e8b1ab18497a378d4+6776953475fcd22a5a7511ea8191922f33785f7f"})
                else:
                    reasons.append("pending_anchor_unproven")
        # Sparse ambiguous/delivered siblings can share a proven packet date only
        # when identity/recipient/material bind them to a complete group anchor.
        for row in undated:
            body = row[3]
            if body.get("delivery_state") == "pending":
                continue
            if (not dates or len(material) != 1 or body.get("material_digest") not in material
                    or (not anchors and not any(r[3].get("operating_date") not in (None, "") for r in history))):
                reasons.append("undated_sibling_unbound")
        if not anchors:
            reasons.append("pending_date_anchor_missing")
        if not dates:
            reasons.append("operating_date_unproven")
        if len(dates) > 1:
            reasons.append("same_identity_operating_date_conflict")
        # Fully confirmed, scope-consistent histories do not consume runtime
        # inventory capacity. A later or simultaneous ambiguous attempt remains.
        latest_uncertain = max(datetime.fromisoformat(r[1].replace("Z", "+00:00"))
            for r in history if r[3].get("delivery_state") in {"pending", "ambiguous", "failed"})
        safely_closed = not reasons and len(dates) == 1 and any(
            r[3].get("delivery_state") == "delivered"
            and isinstance(r[3].get("provider_message_id"), str) and r[3]["provider_message_id"]
            and datetime.fromisoformat(r[1].replace("Z", "+00:00")) > latest_uncertain
            for r in history)
        if safely_closed:
            continue
        unresolved = pending  # No compatible terminal proof: preserve every uncertain row.
        effective = next(iter(dates)) if len(dates) == 1 and not reasons else None
        # Only provably EARLIER days are irrelevant. Future/malformed/unknown
        # scope is never skipped, even though it differs from current _scope_day.
        older = effective is not None and effective < selected_date
        classification = "historical_unresolved_outside_current_day" if older else "relevant_unknown" if effective is None or effective > selected_date else "current_day_unresolved"
        if not older:
            relevant.extend(unresolved)
        diagnostics.append({"identity": identity, "classification": classification,
            "effective_operating_date": effective, "unresolved_rows": len(unresolved),
            "delivery_state": "ambiguous" if any(r[3].get("delivery_state") == "ambiguous" for r in unresolved) else "pending",
            "event_ids": [r[0] for r in history], "date_provenance": provenance,
            "reasons": sorted(set(reasons)), "delivery_verified": False,
            "retired": False, "replay_authorized": False})
    relevant.sort(key=lambda r: (datetime.fromisoformat(r[1].replace("Z", "+00:00")), r[0]), reverse=True)
    overflow = len(relevant) > 100
    unproven = any(d['classification'] == 'relevant_unknown' for d in diagnostics)
    return {"scope": {"kind": "operating_day", "operating_date": selected_date, "complete": True},
        "global_history_complete": True, "global_history_rows": len(rows),
        "global_unresolved_rows": len(global_unresolved), "global_unresolved_identities": len({r[3]["identity"] for r in global_unresolved}),
        "protected_unresolved_identities": len(diagnostics),
        "historical_unresolved_identities": sum(d["classification"] == "historical_unresolved_outside_current_day" for d in diagnostics),
        "relevant_unresolved_rows": len(relevant), "relevant_overflow": overflow,
        "complete": not overflow and not unproven, "status": "relevant_inventory_exceeded" if overflow else "scope_proof_unproven" if unproven else "scoped_inventory_complete",
        "relevant_rows": relevant if not overflow else [], "diagnostics": diagnostics,
        "input_sha256": original_digest, "delivery_state_mutated": False, "replay_authorized": False}


_SCOPE_INVENTORY_SQL = "with seeds as materialized (\n    select distinct chatwoot_conversation_id\n    from public.sam_live_stock_conversation_review_events\n    where event_source=%s and event_source='oom_sakkie_rootline_reassessment'\n      and review_json->'rootline_reassessment'->>'delivery_state' in ('pending','ambiguous')\n      and review_json->'rootline_reassessment'->>'owner_user_id'=%s\n      and review_json->'rootline_reassessment'->>'chat_id'=%s\n), history as materialized (\n    select e.review_event_id,e.created_at,e.chatwoot_conversation_id,\n      jsonb_build_object('identity',b.body->'identity','event_id',b.body->'event_id','owner_user_id',b.body->'owner_user_id','chat_id',b.body->'chat_id','material_digest',b.body->'material_digest','operating_date',b.body->'operating_date','result_id',b.body->'result_id','evidence_generation',b.body->'evidence_generation','delivery_state',b.body->'delivery_state','contract_version',b.body->'contract_version','attempt_count',b.body->'attempt_count','language',b.body->'language','notification_kind',b.body->'notification_kind','control_check_state',b.body->'control_check_state','owner_schedule_version',b.body->'owner_schedule_version','owner_plan_fingerprint_version',b.body->'owner_plan_fingerprint_version','owner_schedule_fingerprint',b.body->'owner_schedule_fingerprint','confirmed_predecessor_identity',b.body->'confirmed_predecessor_identity',\n        'answer',case when jsonb_typeof(b.body->'answer')='string'\n          and b.body->>'answer'<>'' then 'present' else null end,\n        'provider_message_id',case when jsonb_typeof(b.body->'provider_message_id')='string'\n          and b.body->>'provider_message_id'<>'' then 'present' else null end,\n        '_body_sha256',pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(b.body::text,'UTF8')),'hex')) as metadata\n    from seeds s join public.sam_live_stock_conversation_review_events e\n      on e.chatwoot_conversation_id=s.chatwoot_conversation_id\n    cross join lateral (select e.review_json->'rootline_reassessment' as body offset 0) b\n    where e.event_source=%s\n), bounded as materialized (\n    select * from history order by created_at,review_event_id limit %s\n)\nselect 'metadata'::text as row_kind,review_event_id,created_at,chatwoot_conversation_id,\n       metadata,null::text as body_sha256\nfrom bounded\nunion all\nselect 'packet'::text,e.review_event_id,e.created_at,e.chatwoot_conversation_id,b.body,\n       pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(b.body::text,'UTF8')),'hex')\nfrom public.sam_live_stock_conversation_review_events e\ncross join lateral (select e.review_json->'rootline_reassessment' as body offset 0) b\nwhere e.event_source=%s and e.review_event_id=any(%s)\norder by 1,3,2"

_SCOPE_METADATA_LIMIT = 4096
_SCOPE_METADATA_BYTES = 4 * 1024 * 1024
_SCOPE_CONTRACT = "rootline_operating_day_delivery_inventory.v1"


def _read_scope_inventory(cursor, owner, chat, event_ids):
    if (not isinstance(event_ids, list) or len(event_ids) > _UNRESOLVED_LIMIT
            or any(not isinstance(value, str) or not value for value in event_ids)
            or len(event_ids) != len(set(event_ids))):
        raise RuntimeError("rootline_unresolved_delivery_selection_invalid")
    cursor.execute(_SCOPE_INVENTORY_SQL,
        (EVENT_SOURCE, owner, chat, EVENT_SOURCE, _SCOPE_METADATA_LIMIT + 1, EVENT_SOURCE, event_ids))
    metadata, packets = [], []
    for row in cursor.fetchall():
        if not isinstance(row, (tuple, list)) or len(row) != 6:
            raise RuntimeError("rootline_unresolved_delivery_scope_envelope_invalid")
        kind, event_id, at, conversation, body, body_sha = row
        stamp = at.isoformat() if isinstance(at, datetime) else at
        if kind == "metadata":
            metadata.append([event_id, stamp, conversation, body])
        elif kind == "packet":
            packets.append(([event_id, stamp, conversation, body], body_sha))
        else:
            raise RuntimeError("rootline_unresolved_delivery_scope_envelope_invalid")
    # The sentinel is NOT a delivery limit increase. No partial identity group
    # or historical read can be classified when this independent budget fails.
    if len(metadata) > _SCOPE_METADATA_LIMIT:
        raise RuntimeError("rootline_unresolved_delivery_metadata_capacity_exceeded")
    encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > _SCOPE_METADATA_BYTES:
        raise RuntimeError("rootline_unresolved_delivery_metadata_bytes_exceeded")
    if len(packets) != len(event_ids) or {row[0][0] for row in packets} != set(event_ids):
        raise RuntimeError("rootline_unresolved_delivery_selected_history_incomplete")
    return metadata, packets, sha256(encoded).hexdigest(), len(encoded)


def _load_scoped_unresolved(cursor, owner, chat, operating_date):
    first, _, fingerprint, byte_count = _read_scope_inventory(cursor, owner, chat, [])
    try:
        projected = _classify_delivery_history(first, owner=owner, chat=chat,
            operating_date=operating_date, complete=True)
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeError("rootline_unresolved_delivery_scope_unbound") from exc
    if projected["relevant_overflow"]:
        raise RuntimeError("rootline_unresolved_delivery_inventory_exceeded")
    if projected["complete"] is not True:
        raise RuntimeError("rootline_unresolved_delivery_scope_unproven")
    chosen = projected["relevant_rows"]
    selected = [row[0] for row in chosen]
    raw_rows = []
    if selected:
        second, packets, second_fingerprint, _ = _read_scope_inventory(cursor, owner, chat, selected)
        if second_fingerprint != fingerprint or second != first:
            raise RuntimeError("rootline_unresolved_delivery_inventory_changed")
        expected = {row[0]: row for row in chosen}
        for envelope, body_sha in packets:
            prior = expected[envelope[0]]
            if (not isinstance(body_sha, str) or re.fullmatch(r"[0-9a-f]{64}", body_sha) is None
                    or prior[3].get("_body_sha256") != body_sha
                    or envelope[:3] != prior[:3]):
                raise RuntimeError("rootline_unresolved_delivery_packet_changed")
            raw_rows.append(envelope)
        raw_rows.sort(key=lambda row: (datetime.fromisoformat(row[1].replace("Z", "+00:00")), row[0]), reverse=True)
    reduced = _reduce_unresolved_rows([(row[3], row[2]) for row in raw_rows], owner, chat)
    historical = [row["identity"] for row in projected["diagnostics"]
        if row["classification"] == "historical_unresolved_outside_current_day"]
    history = {key: projected[key] for key in ("global_unresolved_rows", "global_unresolved_identities",
        "protected_unresolved_identities", "historical_unresolved_identities", "relevant_unresolved_rows")}
    history.update(complete=True, coverage="full_same_identity_histories_from_all_pending_or_ambiguous_seeds",
        metadata_rows=len(first), metadata_bytes=byte_count, metadata_sha256=fingerprint,
        metadata_row_limit=_SCOPE_METADATA_LIMIT, metadata_byte_limit=_SCOPE_METADATA_BYTES,
        finite_headroom=True, source_history_mutated=False)
    historical_proofs = {}
    historical_groups = {identity: [] for identity in historical}
    for row in first:
        if row[2] in historical_groups:
            historical_groups[row[2]].append(row)
    for identity, group in historical_groups.items():
        events = sorted([[row[0], _scope_utc(row[1]), row[3]["_body_sha256"]] for row in group],
            key=lambda row: (row[1], row[0]), reverse=True)
        historical_proofs[identity] = {"identity": identity, "events": events}
    return {**reduced, "contract_version": _SCOPE_CONTRACT, "scope": projected["scope"],
        "global_history": history, "historical_unresolved_identities": historical,
        "historical_identity_proofs": historical_proofs,
        "history_diagnostics": projected["diagnostics"]}


def _scope_utc(value):
    from datetime import timezone
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise RuntimeError("rootline_unresolved_delivery_history_time_unbound")
    return stamp.astimezone(timezone.utc).isoformat()


def _load_expected_identity_history(cursor, identity, payload):
    if not isinstance(payload, dict) or set(payload) != {"expected_history"}:
        raise RuntimeError("rootline_unresolved_delivery_history_proof_invalid")
    expected = payload["expected_history"]
    if (not isinstance(expected, dict) or set(expected) != {"identity", "events"}
            or expected.get("identity") != identity or not isinstance(expected.get("events"), list)
            or not 0 < len(expected["events"]) <= _SCOPE_METADATA_LIMIT):
        raise RuntimeError("rootline_unresolved_delivery_history_proof_invalid")
    for event in expected["events"]:
        if (not isinstance(event, list) or len(event) != 3 or not isinstance(event[0], str) or not event[0]
                or not isinstance(event[2], str) or re.fullmatch(r"[0-9a-f]{64}", event[2]) is None
                or _scope_utc(event[1]) != event[1]):
            raise RuntimeError("rootline_unresolved_delivery_history_proof_invalid")
    if len({event[0] for event in expected["events"]}) != len(expected["events"]):
        raise RuntimeError("rootline_unresolved_delivery_history_proof_invalid")
    cursor.execute("""with ordered as materialized (
        select review_json->'rootline_reassessment' as body,review_event_id,created_at,
          row_number() over(order by created_at desc,review_event_id desc) as position,
          pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
              (review_json->'rootline_reassessment')::text,'UTF8')),'hex') as body_sha256
        from public.sam_live_stock_conversation_review_events
        where event_source=%s and chatwoot_conversation_id=%s
        order by created_at desc,review_event_id desc limit %s
    ), sized as (
        select *,sum(case when position<=10 then octet_length(body::text) else 0 end) over() as visible_bytes
        from ordered
    ) select case when position<=10 and visible_bytes<=%s then body else null end,
        review_event_id,created_at,body_sha256,visible_bytes
      from sized order by created_at desc,review_event_id desc""",
        (EVENT_SOURCE, identity, len(expected["events"]) + 1, _SCOPE_METADATA_BYTES))
    rows = cursor.fetchall()
    observed = [[row[1], _scope_utc(row[2]), row[3]] for row in rows]
    if observed != expected["events"]:
        raise RuntimeError("rootline_unresolved_delivery_historical_identity_changed")
    if any(type(row[4]) is not int or row[4] > _SCOPE_METADATA_BYTES for row in rows):
        raise RuntimeError("rootline_unresolved_delivery_historical_body_bytes_exceeded")
    # Preserve the existing latest-ten body/enrichment contract. Other siblings
    # contribute only immutable envelope/hash proof, never unbounded body transfer.
    return [(row[0],) for row in rows[:10]]
