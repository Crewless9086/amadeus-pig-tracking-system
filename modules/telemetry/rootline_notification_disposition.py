"""Bounded reads of approved historical dispositions on the canonical notice ledger."""
import hashlib
import json

CONTRACT = "rootline_historical_notification_disposition.v1"
MANIFEST_SHA = "58dc6a2c974c09b6a26b01e7398139c676f5b0d374eff5403ea25e617c9800a6"
TABLE = "public.sam_live_stock_conversation_review_events"
SOURCE = "rootline_irrigation_execution"
BATCH = 128
MAX_CANDIDATES = 1024


def expected_record(event, envelope_id, owner_user_id, chat_id):
    from modules.oom_sakkie.rootline_transition_notifications import transition
    from modules.telemetry.rootline_irrigation_execution_store import _event_id, _stored_event_body
    if (not isinstance(event, dict) or event.get("event_id") != envelope_id
            or not isinstance(owner_user_id, str) or not owner_user_id
            or owner_user_id != chat_id):
        return None
    projected = transition(event)
    if not projected or projected[0] not in {"Started", "Completed", "Stopped", "Adopted"}:
        return None
    state, payload = projected
    identity = payload["notification_identity"]
    body = dict(execution_id=event["execution_id"], transition_event_id=envelope_id,
        notification_identity=identity, family_card_identity=identity+":"+state.upper(),
        notification_state=state, owner_user_id=owner_user_id, chat_id=chat_id,
        notification_disposition="historical_suppressed", disposition_contract=CONTRACT,
        disposition_manifest_sha256=MANIFEST_SHA,
        transition_payload_sha256=hashlib.sha256(json.dumps(event, sort_keys=True,
            separators=(",", ":"), default=str).encode()).hexdigest(),
        disposition_reason="approved_exact_historical_catchup_omission",
        delivery_confirmed=False, delivery_ambiguous=False,
        delivery_definitely_not_sent=False, provider_message_id="")
    key = _event_id("record_notification_delivery", body)
    return key, _stored_event_body("record_notification_delivery", body, key)


def suppressed_ids(cursor, items, recipient, *, source=SOURCE):
    expected = {}
    for event, envelope_id in items:
        record = expected_record(event, envelope_id, recipient.get("owner_user_id"), recipient.get("chat_id"))
        if record:
            expected[record[0]] = (envelope_id, record[1])
    if not expected:
        return set()
    cursor.execute("select review_event_id,review_json->'rootline_execution' from " + TABLE +
        " where event_source=%s and review_event_id=any(%s)", (source, list(expected)))
    suppressed = set()
    for key, actual in cursor.fetchall():
        wanted = expected.get(key)
        # JSON equality alone treats 0 as False; retain exact flag types.
        if (wanted and isinstance(actual, dict) and actual == wanted[1]
                and all(actual.get(k) is False for k in
                    ("delivery_confirmed", "delivery_ambiguous", "delivery_definitely_not_sent"))):
            suppressed.add(wanted[0])
    return suppressed


CANDIDATE_SQL = """select e.review_json->'rootline_execution',
    n.review_json->'rootline_execution',e.review_event_id,e.created_at
from public.sam_live_stock_conversation_review_events e
left join lateral (
 select r.review_json from public.sam_live_stock_conversation_review_events r
 where r.event_source=%s
 and r.review_json->'rootline_execution'->>'action'='record_notification_delivery'
 and r.review_json->'rootline_execution'->>'transition_event_id'=e.review_event_id
 and (r.review_json->'rootline_execution'->>'notification_disposition' is null
      or coalesce(r.review_json->'rootline_execution'->>'delivery_confirmed','false')='true'
      or coalesce(r.review_json->'rootline_execution'->>'delivery_ambiguous','false')='true'
      or coalesce(r.review_json->'rootline_execution'->>'notification_projection_rejected','false')='true')
 order by (coalesce(r.review_json->'rootline_execution'->>'delivery_confirmed','false')='true') desc,
 r.created_at desc,r.review_event_id desc limit 1
) n on true
where e.event_source=%s and e.created_at >= %s and e.created_at <= clock_timestamp()
 and (%s::timestamptz is null or (e.created_at,e.review_event_id)>(%s::timestamptz,%s::text))
 and e.review_json->'rootline_execution'->>'action' in
 ('mark_active','record_completed','mark_auxiliary_active','record_auxiliary_completed',
  'record_auxiliary_control_pulse_stopped','mark_borehole_active','record_borehole_completed','record_eskom_completed')
 and coalesce(n.review_json->'rootline_execution'->>'delivery_confirmed','false')!='true'
 and coalesce(n.review_json->'rootline_execution'->>'delivery_ambiguous','false')!='true'
 and coalesce(n.review_json->'rootline_execution'->>'notification_projection_rejected','false')!='true'
order by e.created_at,e.review_event_id limit %s"""


def load_candidates(cursor, epoch, recipient, *, source=SOURCE):
    if (not isinstance(recipient, dict) or not isinstance(recipient.get("owner_user_id"), str)
            or not recipient["owner_user_id"] or recipient["owner_user_id"] != recipient.get("chat_id")):
        return {"epoch": epoch, "transitions": [], "scan_complete": False,
            "status": "notification_recipient_unproven"}
    result = []
    after_time, after_id = None, ""
    for _ in range(MAX_CANDIDATES // BATCH):
        cursor.execute(CANDIDATE_SQL, (source, source, epoch["since"],
            after_time, after_time, after_id, BATCH))
        rows = cursor.fetchall()
        suppressed = suppressed_ids(cursor, [(row[0], row[2]) for row in rows], recipient, source=source)
        for event, notice, key, stamp in rows:
            if key not in suppressed:
                result.append({"transition": event, "notification": notice or {}, "review_event_id": key})
                if len(result) == 8:
                    return {"epoch": epoch, "transitions": result, "scan_complete": True}
        if len(rows) < BATCH:
            return {"epoch": epoch, "transitions": result, "scan_complete": True}
        after_time, after_id = rows[-1][3], rows[-1][2]
    return {"epoch": epoch, "transitions": result, "scan_complete": False,
        "status": "notification_scan_incomplete"}
