from datetime import datetime
from zoneinfo import ZoneInfo
import hashlib
import pytest

from modules.oom_sakkie.rootline_daily_presentation import (
    compose_daily_rootline_manager_item, compose_daily_rootline_plan,
    owner_notification_required, present_daily_rootline_plan,
)

SAST = ZoneInfo("Africa/Johannesburg")


def result(*, cutoff="2026-08-09T06:55:00+02:00", b="Hold", c="Hold", reason="Observed rain supports Hold."):
    return {"success": True, "evidence_cutoff": cutoff, "overall_status": "Hold",
        "recommendations": [
            {"subject": "B12345", "status": b, "reason": reason, "preferred_window": "07:30–08:30 SAST"},
            {"subject": "C12345", "status": c, "reason": reason, "preferred_window": "Unavailable"},
            {"subject": "borehole", "status": "Hold", "reason": "Not authorized."}],
        "owner_brief": {"family_fact_needed": "", "reassess": "At 07:15 SAST or on material evidence."},
        "current_power": {"battery_soc_pct": 2, "solar_power_w": 0, "grid_power_w": 0}}


def store():
    rows = {}
    def use(action, identity, payload):
        if action == "load_identity": return rows.get(identity)
        if action == "claim_pending":
            created = identity not in rows; rows.setdefault(identity, dict(payload)); return {"success": True, "created": created}
        if action.startswith("mark_") or action.startswith("claim_retry_"):
            rows[identity] = {**rows.get(identity, {}), **dict(payload)}; return {"success": True, "created": True}
    return rows, use


def delivery(calls):
    def send(parsed, packet, **kwargs):
        calls.append((parsed, packet, kwargs))
        return {"success": True, "status": "family_message_delivered",
                "telegram_message_id": "5001", "provider_timestamp": "2026-08-09T05:01:00+00:00",
                "telegram_sends": 1, "telegram_edits": 0}
    return send


def test_first_fresh_tick_after_0700_sends_one_daily_plan_and_replay_is_silent():
    rows, state = store(); calls = []; now = datetime(2026, 8, 9, 7, 1, tzinfo=SAST)
    actionable = lambda: {**result(), "owner_brief": {
        "family_fact_needed": "Should ROOTLINE proceed?", "reassess": "At 07:15 SAST."}}
    first = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=actionable,
        state_store=state, deliver=delivery(calls), now=now)
    replay = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=actionable,
        state_store=state, deliver=delivery(calls), now=now)
    assert first["status"] == "rootline_daily_delivered" and first["telegram_sends"] == 1
    assert replay["status"] == "rootline_daily_replayed_noop" and replay["telegram_sends"] == 0
    assert len(calls) == 1 and len(rows) == 1


def test_first_no_action_daily_plan_is_visible_and_internal_tokens_never_render():
    rows, state = store(); calls = []; now = datetime(2026, 8, 9, 7, 1, tzinfo=SAST)
    quiet = result(b="Recommend", c="Hold", reason="durable parent objective")
    quiet["irrigation_lifecycle"] = {
        "B12345": {"state": "Eligible"}, "C12345": {"state": "Held"}}
    quiet["recommendations"][0]["preferred_window"] = "now_after_fresh_execution_revalidation"
    outcome = present_daily_rootline_plan(owner_user_id="42", chat_id="42",
        specialist_loader=lambda: quiet, state_store=state, deliver=delivery(calls), now=now)
    assert outcome["status"] == "rootline_daily_delivered"
    assert outcome["telegram_sends"] == 1
    assert len(calls) == len(rows) == 1
    rendered = compose_daily_rootline_plan(quiet)
    assert "now_after_fresh_execution_revalidation" not in rendered
    assert "durable parent objective" not in rendered
    assert owner_notification_required(quiet) is False


def test_delayed_refresh_waits_without_claim_then_sends_when_fresh():
    rows, state = store(); calls = []; now = datetime(2026, 8, 9, 7, 5, tzinfo=SAST)
    waiting = present_daily_rootline_plan(owner_user_id="42", chat_id="42",
        specialist_loader=lambda: result(cutoff="2026-08-09T05:00:00+02:00"),
        state_store=state, deliver=delivery(calls), now=now)
    fresh = present_daily_rootline_plan(owner_user_id="42", chat_id="42",
        specialist_loader=lambda: result(cutoff="2026-08-09T07:04:00+02:00"),
        state_store=state, deliver=delivery(calls), now=now)
    assert waiting["status"] == "rootline_daily_waiting_for_fresh_evidence"
    assert rows and fresh["status"] == "rootline_daily_delivered" and len(calls) == 1


def test_rain_hold_is_clean_and_power_does_not_rank_gravity_fed_zones():
    text = compose_daily_rootline_plan(result())
    assert "<b>B Camp:</b> Current plan status unavailable" in text
    assert "<b>C Camp:</b> Current plan status unavailable" in text
    assert "Lifecycle:" not in text and "ROOTLINE must claim" not in text
    assert "Started: no" not in text and "Completed: no" not in text
    assert "Observed rain supports Hold" in text
    assert "SOC" not in text and "solar" not in text.casefold() and "grid" not in text.casefold()
    assert "No action needed" not in text and "What I need from you" not in text


def test_recommendation_never_claims_irrigation_executed():
    text = compose_daily_rootline_plan(result(b="Recommend", c="Run"))
    assert "Current plan status unavailable" in text
    assert ">Run<" not in text and ":</b> Run" not in text


def test_completed_canonical_lifecycle_never_maps_to_hold():
    value = result(b="Do Not Run", c="Hold")
    value["irrigation_lifecycle"] = {
        "B12345": {"contract_version": "rootline_zone_lifecycle.v1",
                    "zone_id": "B12345", "state": "Completed",
                    "reason": "Verified shutdown and runtime.",
                    "next_action_owner": "ROOTLINE",
                    "next_action": "Reassess at the next governed due time.",
                    "completion_evidence": {"zone_id":"B12345","shutdown_verified":True,
                        "objective_satisfied":True,
                        "shutdown_evidence":{"authoritative":True,"state":"OFF"}}},
        "C12345": {"contract_version": "rootline_zone_lifecycle.v1",
                    "zone_id": "C12345", "state": "Held",
                    "reason": "Fresh observed rain.",
                    "next_action_owner": "ROOTLINE",
                    "next_action": "Reassess when weather changes."},
    }
    text = compose_daily_rootline_plan(value)
    assert "<b>B Camp:</b> Controller OFF verified" in text
    assert "Lifecycle:" not in text
    assert "B Camp:</b> Plan on hold" not in text


def test_volatile_cutoff_and_formatting_never_change_material_decision_content():
    from modules.oom_sakkie.rootline_reassessment_lifecycle import _material_digest
    a = result(cutoff="2026-08-09T06:55:00+02:00")
    b = {**result(cutoff="2026-08-09T06:56:00+02:00"), "generated_at": "later"}
    assert _material_digest(a) == _material_digest(b)
    reordered = {**b, "overall_status": "  Hold ",
        "recommendations": list(reversed([{**row, "reason": "  " + str(row.get("reason") or "").replace(" ", "   ") + "  "}
                                            for row in b["recommendations"]]))}
    assert _material_digest(a) == _material_digest(reordered)


def test_proven_zero_delivery_failure_retries_once_then_is_silent():
    rows, state = store(); calls = []; now = datetime(2026, 8, 9, 7, 1, tzinfo=SAST)
    def send(parsed, packet, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return {"success": False, "status": "provider_rejected_before_send", "telegram_sends": 0,
                    "delivery_definitely_not_sent": True}
        return {"success": True, "status": "family_message_delivered",
                "telegram_message_id": "5002", "telegram_sends": 1}
    first = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
        state_store=state, deliver=send, now=now)
    second = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
        state_store=state, deliver=send, now=now)
    replay = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
        state_store=state, deliver=send, now=now)
    assert first["status"] == "rootline_daily_delivery_failed_retryable"
    assert second["status"] == "rootline_daily_delivered" and second["telegram_sends"] == 1
    assert replay["status"] == "rootline_daily_replayed_noop" and len(calls) == 2


def test_contained_or_unknown_delivery_is_ambiguous_and_never_retried():
    for first_shape in (
        {"success": False, "status": "family_message_delivery_contained", "telegram_sends": 0},
        {"success": False, "status": "unexpected_transport_failure", "telegram_sends": 0},
    ):
        rows, state = store(); calls = []; now = datetime(2026, 8, 9, 7, 1, tzinfo=SAST)
        def send(*args, **kwargs):
            calls.append(1); return dict(first_shape)
        first = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
            state_store=state, deliver=send, now=now)
        replay = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
            state_store=state, deliver=send, now=now)
        assert first["status"] == replay["status"] == "rootline_daily_delivery_ambiguous"
        assert len(calls) == 1 and replay["telegram_sends"] == 0


@pytest.mark.parametrize("language", ["en", "af"])
def test_known_zero_retry_executes_through_real_family_delivery_lifecycle_once(language):
    from modules.oom_sakkie.family_message_lifecycle import deliver_family_result
    daily_rows, daily_state = store(); lifecycle_rows = {}; sender_calls = []
    now = datetime(2026, 8, 9, 7, 1, tzinfo=SAST)
    def event_store(action, identity, payload):
        if action == "load":
            return list(lifecycle_rows.values())
        if action == "record":
            created = identity not in lifecycle_rows
            lifecycle_rows.setdefault(identity, dict(payload)); return {"success": True, "created": created}
    def sender(chat, text):
        sender_calls.append(text)
        if len(sender_calls) == 1:
            return {"success": False, "status": "provider_rejected_before_send",
                    "delivery_definitely_not_sent": True}
        return {"success": True, "telegram_message_id": "5003",
                "provider_timestamp": "2026-08-09T05:16:00+00:00"}
    def real_delivery(parsed, packet, **kwargs):
        authority = kwargs.get("delivery_retry_authority")
        if authority:
            from modules.oom_sakkie.family_message_lifecycle import localize_recipient_result
            from modules.oom_sakkie.family_presentation import envelope
            final_text = envelope(localize_recipient_result(parsed, packet, "ROOTLINE")["answer"])
            assert authority.text_sha256 == hashlib.sha256(final_text.encode()).hexdigest()
            assert final_text.startswith("<b>🌿 ROOTLINE")
        return deliver_family_result(parsed, packet, event_store=event_store, sender=sender, **kwargs)
    first = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
        state_store=daily_state, deliver=real_delivery, now=now, language=language)
    original_packet = next(iter(daily_rows.values())).copy()
    second = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
        state_store=daily_state, deliver=real_delivery, now=now, language=language)
    replay = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
        state_store=daily_state, deliver=real_delivery, now=now, language=language)
    assert first["status"] == "rootline_daily_delivery_failed_retryable"
    assert second["status"] == "rootline_daily_delivered"
    assert replay["status"] == "rootline_daily_replayed_noop"
    assert len(sender_calls) == 2
    assert sender_calls[0] == sender_calls[1]
    assert ("Vandag se plan" if language == "af" else "Today's plan") in sender_calls[1]
    assert next(iter(daily_rows.values()))["answer"] == original_packet["answer"]
    assert next(iter(daily_rows.values()))["material_digest"] == original_packet["material_digest"]
    assert any(key.endswith("-DELIVERY-ATTEMPT") for key in lifecycle_rows)
    assert any(key.endswith("-DELIVERY-RETRY-2") for key in lifecycle_rows)


@pytest.mark.parametrize("language", ["en", "af"])
def test_daily_retry_authority_cannot_authorize_changed_text_or_ambiguous_delivery(language):
    from modules.oom_sakkie.family_message_lifecycle import deliver_family_result
    for ambiguous in (False, True):
        _, state = store(); events = {}; sends = []
        now = datetime(2026, 8, 9, 7, 1, tzinfo=SAST)
        def event_store(action, identity, payload):
            if action == "load":
                return list(events.values())
            created = identity not in events
            events.setdefault(identity, dict(payload))
            return {"success": True, "created": created}
        def sender(chat, text):
            sends.append(text)
            return {"success": False, "status": "synthetic_provider_failure",
                    **({} if ambiguous else {"delivery_definitely_not_sent": True})}
        def deliver(parsed, packet, **kwargs):
            if kwargs.get("delivery_retry_authority"):
                packet = {**packet, "answer": packet["answer"] + "\nChanged after authority."}
            return deliver_family_result(parsed, packet, event_store=event_store, sender=sender, **kwargs)
        first = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
            state_store=state, deliver=deliver, now=now, language=language)
        again = present_daily_rootline_plan(owner_user_id="42", chat_id="42", specialist_loader=result,
            state_store=state, deliver=deliver, now=now, language=language)
        assert first["status"] == ("rootline_daily_delivery_ambiguous" if ambiguous else
                                   "rootline_daily_delivery_failed_retryable")
        assert again["status"] == "rootline_daily_delivery_ambiguous"
        assert len(sends) == 1


def test_started_completed_and_intervention_are_separate_visible_event_words():
    source = __import__("inspect").getsource(
        __import__("modules.oom_sakkie.telegram_gateway", fromlist=["handle_rootline_reassessment_trigger"]))
    assert "Started" in source and "Completed" in source and "Intervention" in source
    assert "automatic segment two" not in compose_daily_rootline_plan(result())


def test_live_backend_tokens_are_not_exposed_and_hold_never_claims_eligibility():
    value = result(b="Recommend", c="Hold", reason="now_after_fresh_execution_revalidation")
    value["irrigation_lifecycle"] = {
        "B12345": {"contract_version": "rootline_zone_lifecycle.v1", "zone_id": "B12345",
                    "state": "Eligible", "reason": "now_after_fresh_execution_revalidation",
                    "next_action_owner": "ROOTLINE",
                    "next_action": "ROOTLINE must claim existing canonical execution exactly once"},
        "C12345": {"contract_version": "rootline_zone_lifecycle.v1", "zone_id": "C12345",
                    "state": "Eligible", "reason": "zone_decision_not_run_now",
                    "next_action_owner": "ROOTLINE",
                    "next_action": "ROOTLINE must claim existing canonical execution exactly once"},
    }
    text = compose_daily_rootline_plan(value)
    assert "B Camp:</b> Ready after the final safety check" in text
    assert "C Camp:</b> Checking safely" in text
    for internal in ("Lifecycle", "Eligible", "now_after", "zone_decision", "claim existing"):
        assert internal not in text


def test_eligible_conflicting_with_insufficient_deficit_is_revalidated_not_ready():
    value = result(b="Hold", c="Hold",
                   reason="Available evidence does not establish enough current deficit for irrigation.")
    value["irrigation_lifecycle"] = {zone: {
        "contract_version": "rootline_zone_lifecycle.v1", "zone_id": zone,
        "state": "Eligible", "reason": "internal_ready_token",
        "next_action_owner": "ROOTLINE", "next_action": "claim execution",
    } for zone in ("B12345", "C12345")}
    english = compose_daily_rootline_plan(value, language="en")
    afrikaans = compose_daily_rootline_plan(value, language="af")
    assert "B Camp:</b> Checking safely" in english
    assert "C Camp:</b> Checking safely" in english
    assert "B Kamp:</b> Kontroleer veiligheid" in afrikaans
    assert "Ready after" not in english and "Gereed na" not in afrikaans


def test_next_check_aware_and_naive_sast_are_not_shifted_twice():
    for timestamp in ("2026-08-23T22:45:15+02:00", "2026-08-23T22:45:15"):
        value = result()
        value["owner_brief"] = {"family_fact_needed": "", "reassess": timestamp}
        text = compose_daily_rootline_plan(value)
        assert "around 22:45" in text
        assert "around 00:45" not in text


def test_validated_started_and_failed_lifecycle_override_conflicting_recommendations_en_af():
    value = result(b="Hold", c="Recommend", reason="active_execution")
    value["irrigation_lifecycle"] = {
        "B12345": {"contract_version":"rootline_zone_lifecycle.v1","zone_id":"B12345",
            "state":"Started","reason":"active_execution","next_action_owner":"ROOTLINE",
            "next_action":"verify shutdown"},
        "C12345": {"contract_version":"rootline_zone_lifecycle.v1","zone_id":"C12345",
            "state":"Failed","reason":"contained","next_action_owner":"ROOTLINE",
            "next_action":"reconcile safely"},
    }
    english = compose_daily_rootline_plan(value, language="en")
    afrikaans = compose_daily_rootline_plan(value, language="af")
    assert "B Camp:</b> Currently running" in english
    assert "C Camp:</b> Run outcome unconfirmed — ROOTLINE is reviewing" in english
    assert "B Kamp:</b> Loop tans" in afrikaans
    assert "C Kamp:</b> Lopie se uitkoms onbevestig — ROOTLINE ondersoek dit" in afrikaans
    assert "Held safely" not in english and "Veilig teruggehou" not in afrikaans
    for text in (english, afrikaans):
        assert "active_execution" not in text and "contained" not in text
        assert "Lifecycle" not in text and "Lewensiklus" not in text


def test_every_validated_lifecycle_state_has_human_en_af_projection():
    expected = {
        "Recommended": ("Needs watering", "Moet natgemaak word"),
        "Revalidating": ("Checking safely", "Kontroleer veiligheid"),
        "Eligible": ("Ready after the final safety check", "Gereed na die finale veiligheidskontrole"),
        "Authorized": ("Ready — starting safely", "Gereed — begin veilig"),
        "Started": ("Currently running", "Loop tans"),
        "Completed": ("Controller OFF verified", "Beheerder AF geverifieer"),
        "Held": ("Plan on hold", "Plan wag"),
        "Failed": ("Run outcome unconfirmed — ROOTLINE is reviewing",
                   "Lopie se uitkoms onbevestig — ROOTLINE ondersoek dit"),
    }
    for state, (en, af) in expected.items():
        value = result(b="Recommend", c="Recommend") if state == "Eligible" else result(b="Hold", c="Hold")
        value["irrigation_lifecycle"] = {zone: {
            "contract_version":"rootline_zone_lifecycle.v1","zone_id":zone,
            "state":state,"reason":"internal_reason_token","next_action_owner":"ROOTLINE",
            "next_action":"internal_next_action",
            **({"completion_evidence":{"zone_id":zone,"shutdown_verified":True,
                "objective_satisfied":True,
                "shutdown_evidence":{"authoritative":True,"state":"OFF"}}}
               if state=="Completed" else {})} for zone in ("B12345","C12345")}
        english = compose_daily_rootline_plan(value, language="en")
        afrikaans = compose_daily_rootline_plan(value, language="af")
        assert en in english and af in afrikaans
        if state == "Failed":
            assert "Held safely" not in english and "Veilig teruggehou" not in afrikaans
        assert "internal_reason_token" not in english + afrikaans
        assert "internal_next_action" not in english + afrikaans


def test_completed_owner_wording_requires_exact_canonical_zone_bound_off_evidence():
    genuine = {"zone_id":"B12345","shutdown_verified":True,"objective_satisfied":True,
        "shutdown_evidence":{"authoritative":True,"state":"OFF"}}
    invalid = [
        {},
        {**genuine,"shutdown_verified":False},
        {**genuine,"shutdown_evidence":{"authoritative":False,"state":"OFF"}},
        {**genuine,"shutdown_evidence":{"authoritative":True,"state":"ON"}},
        {**genuine,"zone_id":"C12345"},
        {**genuine,"objective_satisfied":False},
    ]
    for evidence in invalid:
        value=result(b="Hold",c="Hold")
        value["irrigation_lifecycle"]={"B12345":{
            "contract_version":"rootline_zone_lifecycle.v1","zone_id":"B12345",
            "state":"Completed","reason":"spoofed","next_action_owner":"ROOTLINE",
            "next_action":"none","completion_evidence":evidence}}
        for language, neutral in (("en","B Camp:</b> Completion unconfirmed"),("af","B Kamp:</b> Voltooiing onbevestig")):
            text=compose_daily_rootline_plan(value,language=language)
            assert neutral in text
            assert "off and verified" not in text and "af en geverifieer" not in text
    value=result(b="Hold",c="Hold")
    value["irrigation_lifecycle"]={"B12345":{
        "contract_version":"rootline_zone_lifecycle.v1","zone_id":"B12345",
        "state":"Completed","reason":"verified","next_action_owner":"ROOTLINE",
        "next_action":"reassess","completion_evidence":genuine}}
    assert "Controller OFF verified" in compose_daily_rootline_plan(value,language="en")
    assert "Beheerder AF geverifieer" in compose_daily_rootline_plan(value,language="af")


def test_held_only_claims_no_watering_need_when_specific_evidence_proves_it():
    value=result(b="Hold",c="Hold")
    value["irrigation_lifecycle"]={"B12345":{
        "contract_version":"rootline_zone_lifecycle.v1","zone_id":"B12345",
        "state":"Held","reason":"fresh_need_evidence","next_action_owner":"ROOTLINE",
        "next_action":"reassess","watering_need_proven_false":True}}
    assert "B Camp:</b> Not planned — does not need watering" in compose_daily_rootline_plan(value)


def test_no_owner_fact_sentinel_is_not_rendered_as_a_question():
    value = result()
    value["owner_brief"]["family_fact_needed"] = "No owner fact is required now."
    text = compose_daily_rootline_plan(value)
    assert "No owner fact is required now" not in text
    assert "No action needed" not in text and "What I need from you" not in text
    assert "No action needed." not in text


def test_manager_item_uses_same_completed_projection_without_internal_tokens():
    value = result(b="Recommend", c="Hold", reason="now_after_fresh_execution_revalidation")
    value["irrigation_lifecycle"] = {"B12345": {
        "contract_version": "rootline_zone_lifecycle.v1", "zone_id": "B12345",
        "state": "Completed", "reason": "record_completed", "next_action_owner": "ROOTLINE",
        "next_action": "reassess", "completion_evidence": {"zone_id": "B12345",
            "shutdown_verified": True, "objective_satisfied": True,
            "shutdown_evidence": {"authoritative": True, "state": "OFF"}}}}
    item = compose_daily_rootline_manager_item(value, language="en")
    assert "B Camp: Controller OFF verified" in item["title"]
    assert "now_after" not in " ".join(item.values())
    assert item["question"] == ""


def test_all_typed_classifier_reasons_localize_before_actual_daily_family_guard(monkeypatch):
    from modules.oom_sakkie import rootline_daily_presentation as presentation
    from modules.oom_sakkie import daily_farm_manager as daily, farm_manager_runtime as runtime
    from tests.test_oom_sakkie_herd_morning_language import MemoryDelivery, NOW
    memory = MemoryDelivery(monkeypatch)
    for index, (english, afrikaans) in enumerate(presentation._AF_CLASSIFIER_REASONS.items()):
        raw = {"success": True, "result_id": f"ROOTLINE-{index}", "recommendations": [
            {"subject": "B12345", "status": "Hold", "reason": english}],
            "owner_brief": {"family_fact_needed": "If convenient, are the tanks LOW, OK or FULL, and when was that observed?"},
            "owner_questions": [{"fact": "current_tank_observation", "question":
                "If convenient, are the tanks LOW, OK or FULL, and when was that observed?"}]}
        work = runtime._project_rootline_snapshot({"raw": raw}, NOW, "af")
        assert work.work_items[0].why == afrikaans
        assert work.work_items[0].genuine_question == ""
        outcome = daily.run_daily_farm_manager(owner_user_id=str(900+index), chat_id=str(900+index),
            specialist_results=[work], litter_rows=[], now=NOW, language="af",
            deliver=memory.deliver, replace_brief=memory.replace)
        assert outcome["status"] == "daily_manager_presented"
        assert english not in memory.sends[-1][1]
    assert len(memory.sends) == len(presentation._AF_CLASSIFIER_REASONS)


def test_distinct_typed_rootline_owner_decisions_are_not_collapsed_by_daily_concern(monkeypatch):
    from modules.oom_sakkie import daily_farm_manager as daily, farm_manager_runtime as runtime
    from tests.test_oom_sakkie_herd_morning_language import MemoryDelivery, NOW
    memory = MemoryDelivery(monkeypatch)
    def run(fact, question):
        raw = {"success": True, "result_id": "ROOTLINE-ONE", "recommendations": [],
            "owner_brief": {"family_fact_needed": question},
            "owner_questions": [{"fact": fact, "question": question}]}
        work = runtime._project_rootline_snapshot({"raw": raw}, NOW, "en")
        return daily.run_daily_farm_manager(owner_user_id="42", chat_id="42",
            specialist_results=[work], litter_rows=[], now=NOW, language="en",
            deliver=memory.deliver, replace_brief=memory.replace)
    assert run("current_tank_observation", "Are tanks LOW, OK or FULL?")["status"] == "daily_manager_presented"
    assert run("current_tank_observation", "What is the tank level?")["status"] == "daily_manager_routine_coalesced"
    assert run("water_continuity_need", "Is the water need urgent?")["status"] == "daily_manager_presented"
    assert len(memory.sends) == 2 and "Is the water need urgent?" in memory.sends[-1][1]
    assert run("water_continuity_need", "Is the water need urgent?")["status"] == "daily_manager_unchanged_silent"


def mixed_command_plan110():
    return {'success': True,
 'generated_at': '2026-12-05T15:38:34+02:00',
 'evidence_cutoff': '2026-12-05T15:38:34+02:00',
 'operating_date': '2026-12-05',
 'recommendations': [{'subject': 'A12345',
                      'status': 'Not Due',
                      'reason': 'The command programme for this operating day completed; physical '
                                'state and water delivery remain unverified.',
                      'planned_duration_minutes': 60},
                     {'subject': 'B12345',
                      'status': 'Not Due',
                      'reason': 'The command programme for this operating day completed; physical '
                                'state and water delivery remain unverified.',
                      'planned_duration_minutes': 60},
                     {'subject': 'C12345',
                      'status': 'Not Due',
                      'reason': 'The command programme for this operating day completed; physical '
                                'state and water delivery remain unverified.',
                      'planned_duration_minutes': 60},
                     {'subject': 'E12345',
                      'status': 'Run',
                      'reason': 'Current irrigation need and dry observed weather support the '
                                'scheduled irrigation run.',
                      'planned_duration_minutes': 60}],
 'irrigation_lifecycle': {'A12345': {'state': 'Completed',
                                     'reason': 'The planned ON/OFF command programme completed. '
                                               'Physical switch state and water delivery are '
                                               'unverified.',
                                     'zone_id': 'A12345',
                                     'next_action': 'Reassess at the next governed due time.',
                                     'plan_status': {'state': 'completed',
                                                     'reason': 'bound_programme_completion',
                                                     'contract_version': 'rootline_zone_plan_status.v1',
                                                     'execution_authority': False},
                                     'physical_state': 'Unverified',
                                     'acceptance_mode': 'command_accepted',
                                     'contract_version': 'rootline_zone_lifecycle.v1',
                                     'supported_states': ['Recommended',
                                                          'Revalidating',
                                                          'Eligible',
                                                          'Authorized',
                                                          'Started',
                                                          'Requested',
                                                          'Completed',
                                                          'Held',
                                                          'Failed'],
                                     'next_action_owner': 'ROOTLINE',
                                     'completion_evidence': {'zone_id': 'A12345',
                                                             'physical_state': 'Unverified',
                                                             'shutdown_evidence': {},
                                                             'shutdown_verified': False,
                                                             'objective_satisfied': False,
                                                             'command_job_completed': True,
                                                             'qualifies_as_completed_watering': False},
                                     'execution_exceptions': []},
                          'B12345': {'state': 'Completed',
                                     'reason': 'The planned ON/OFF command programme completed. '
                                               'Physical switch state and water delivery are '
                                               'unverified.',
                                     'zone_id': 'B12345',
                                     'next_action': 'Reassess at the next governed due time.',
                                     'plan_status': {'state': 'completed',
                                                     'reason': 'bound_programme_completion',
                                                     'contract_version': 'rootline_zone_plan_status.v1',
                                                     'execution_authority': False},
                                     'physical_state': 'Unverified',
                                     'acceptance_mode': 'command_accepted',
                                     'contract_version': 'rootline_zone_lifecycle.v1',
                                     'supported_states': ['Recommended',
                                                          'Revalidating',
                                                          'Eligible',
                                                          'Authorized',
                                                          'Started',
                                                          'Requested',
                                                          'Completed',
                                                          'Held',
                                                          'Failed'],
                                     'next_action_owner': 'ROOTLINE',
                                     'completion_evidence': {'zone_id': 'B12345',
                                                             'physical_state': 'Unverified',
                                                             'shutdown_evidence': {},
                                                             'shutdown_verified': False,
                                                             'objective_satisfied': False,
                                                             'command_job_completed': True,
                                                             'qualifies_as_completed_watering': False},
                                     'execution_exceptions': []},
                          'C12345': {'state': 'Completed',
                                     'reason': 'The planned ON/OFF command programme completed. '
                                               'Physical switch state and water delivery are '
                                               'unverified.',
                                     'zone_id': 'C12345',
                                     'next_action': 'Reassess at the next governed due time.',
                                     'plan_status': {'state': 'completed',
                                                     'reason': 'bound_programme_completion',
                                                     'contract_version': 'rootline_zone_plan_status.v1',
                                                     'execution_authority': False},
                                     'physical_state': 'Unverified',
                                     'acceptance_mode': 'command_accepted',
                                     'contract_version': 'rootline_zone_lifecycle.v1',
                                     'supported_states': ['Recommended',
                                                          'Revalidating',
                                                          'Eligible',
                                                          'Authorized',
                                                          'Started',
                                                          'Requested',
                                                          'Completed',
                                                          'Held',
                                                          'Failed'],
                                     'next_action_owner': 'ROOTLINE',
                                     'completion_evidence': {'zone_id': 'C12345',
                                                             'physical_state': 'Unverified',
                                                             'shutdown_evidence': {},
                                                             'shutdown_verified': False,
                                                             'objective_satisfied': False,
                                                             'command_job_completed': True,
                                                             'qualifies_as_completed_watering': False},
                                     'execution_exceptions': []},
                          'E12345': {'state': 'Started',
                                     'reason': 'Current irrigation need and dry observed weather '
                                               'support the scheduled irrigation run.',
                                     'zone_id': 'E12345',
                                     'next_action': 'Controller reported ON; ROOTLINE owns the '
                                                    'scheduled stop.',
                                     'plan_status': {'state': 'running',
                                                     'reason': 'Current irrigation need and dry '
                                                               'observed weather support the '
                                                               'scheduled irrigation run.',
                                                     'contract_version': 'rootline_zone_plan_status.v1',
                                                     'execution_authority': False},
                                     'physical_state': 'Unverified',
                                     'acceptance_mode': 'command_accepted',
                                     'contract_version': 'rootline_zone_lifecycle.v1',
                                     'supported_states': ['Recommended',
                                                          'Revalidating',
                                                          'Eligible',
                                                          'Authorized',
                                                          'Started',
                                                          'Requested',
                                                          'Completed',
                                                          'Held',
                                                          'Failed'],
                                     'next_action_owner': 'ROOTLINE',
                                     'execution_exceptions': []}}}

@pytest.mark.parametrize("language,label", [("en", "A Camp: "), ("af", "A Kamp: ")])
def test_mixed_command_completion_reason_names_its_camp110(language, label):
    text = compose_daily_rootline_plan(mixed_command_plan110(), language=language)
    assert label + "The command programme for this operating day completed" in text
    assert "physical state and water delivery remain unverified" in text
    if language == "en":
        assert "E Camp:</b> Programme running" in text
    assert "\n\nThe command programme for this operating day completed" not in text


def test_reason_origin_follows_selected_zone_not_display_order110():
    value = mixed_command_plan110()
    value["recommendations"].reverse()
    assert "C Camp: The command programme" in compose_daily_rootline_plan(value)


def test_homogeneous_completed_reason_keeps_existing_wording110():
    value = mixed_command_plan110()
    from copy import deepcopy
    value["irrigation_lifecycle"]["E12345"] = deepcopy(value["irrigation_lifecycle"]["A12345"])
    value["irrigation_lifecycle"]["E12345"]["zone_id"] = "E12345"
    value["irrigation_lifecycle"]["E12345"]["completion_evidence"]["zone_id"] = "E12345"
    value["recommendations"][3] = {**value["recommendations"][0], "subject": "E12345"}
    text = compose_daily_rootline_plan(value)
    assert "E Camp:</b> Programme completed" in text
    assert "\n\nThe command programme for this operating day completed" in text


def test_mixed_exception_reason_is_scoped_and_html_escaped110():
    value = mixed_command_plan110()
    value["recommendations"][0]["reason"] = "Inspection needed: valve <A> remains unverified."
    assert "A Camp: Inspection needed: valve &lt;A&gt; remains unverified." in compose_daily_rootline_plan(value)


@pytest.mark.parametrize("language,label,running", [("en", "A Camp: ", "Programme running"), ("af", "A Kamp: ", "Program loop")])
def test_missing_recommendation_retained_running_lifecycle_keeps_reason_scoped110(language,label,running):
    value = mixed_command_plan110()
    value["recommendations"] = value["recommendations"][:3]
    text = compose_daily_rootline_plan(value, language=language)
    assert label + "The command programme for this operating day completed" in text
    assert "\n\nThe command programme for this operating day completed" not in text
    assert "E " + ("Kamp" if language == "af" else "Camp") + ":</b> " in text
    assert running in text
