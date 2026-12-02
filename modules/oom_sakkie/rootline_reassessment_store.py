"""Append-only persistence for ROOTLINE reassessment notification state."""
from __future__ import annotations
from modules.oom_sakkie.bounded_postgres_read import connect_bounded_read

EVENT_SOURCE = "oom_sakkie_rootline_reassessment"


def rootline_reassessment_state_store(action, identity, payload):
    if action in {"load_delivered", "load_identity"}:
        return _load(action, identity)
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


def _load(action, identity):
    with connect_bounded_read() as connection:
        with connection.cursor() as cursor:
            if action == "load_identity":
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
                # Use the existing source/time index in order, rather than
                # sorting every observation. No age or intermediate row limit:
                # observations cannot hide the last confirmed delivery.
                cursor.execute("""select body from (
                    select review_json->'rootline_reassessment' as body,
                           created_at,review_event_id
                    from public.sam_live_stock_conversation_review_events
                    where event_source=%s
                    order by created_at desc,review_event_id desc offset 0
                ) ordered_source
                where body->>'owner_user_id'=%s and body->>'chat_id'=%s
                  and body->>'delivery_state'='delivered'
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
