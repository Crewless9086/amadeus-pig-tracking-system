from datetime import datetime, timezone

from modules.oom_sakkie.farm_manager_loop import (Authority, FamilyBrief, Provenance,
    SpecialistWorkItem, WorkState)
from modules.oom_sakkie.owner_response_composer import (compose_manager_brief,
    compose_rootline, compose_weight_preview)
from modules.oom_sakkie.rootline_reassessment_lifecycle import reassess_rootline, record_reassessment_delivery
from modules.oom_sakkie.herdmaster_weight_preview import preview_grouped_herd_weights

from tests.test_oom_sakkie_rootline_reassessment_delivery import complete_plan_fixture

NOW=datetime(2026,8,4,6,0,tzinfo=timezone.utc)

def rootline(c="Hold"):
    return complete_plan_fixture({"success":True,"overall_status":"Plan ready","operating_date":"2026-08-04", "generated_at":"2026-08-04T08:00:00+02:00",
        "current_power":{"battery_soc_pct":41,"solar_power_w":0,"load_power_w":776,"grid_power_w":0},
        "battery_policy":{"governing_reserve_soc_pct":63},
        "recommendations":[
            {"subject":"B12345","status":"Hold","reason":"Reserve is below the governing target."},
            {"subject":"C12345","status":c,"zone_decision":"Run now" if c == "Recommend" else "Hold",
             "weekly_obligation":{"status":"available","ledger_complete_through":"2026-08-04T08:00:00+02:00",
                 "delivery_debt_days":1,"remaining_weekly_obligation_days":1,"completed_days":3,
                 "expected_days_by_now":4,"week_start":"2026-08-03"},"reason":"Fresh evidence supports this C Camp decision."},
            {"subject":"borehole","status":"Hold","reason":"Current storage does not support pumping."},
            {"subject":"fertilizer_injection","status":"Do Not Run","reason":"Irrigation interlock remains protected."}],
        "owner_brief":{"reassess":"At 10:00 or when material evidence changes.","family_fact_needed":""},
        "next_reassessment":{"trigger":"time_or_change","at":"10:00 SAST"},"result_id":"R1","generation":"G1"})

def test_verbose_rootline_packet_becomes_compact_farm_message_without_b_camp_copy_error():
    packet=rootline()
    packet["recommendations"][1]["reason"]=("Not selected for today's proportional B-Camp plan; "
        "retain the four-day weekly target.")
    answer=compose_rootline(packet)
    assert "<b>🌿 ROOTLINE — WATER &amp; POWER</b>" in answer
    assert "<b>B Camp:</b> Not running" in answer and "<b>C Camp:</b> Not running" in answer
    assert "B-Camp plan" not in answer and "authority" not in answer.lower()
    assert "today's proportional camp plan" in answer
    assert "internal" not in answer.lower() and len(answer)<1200

def test_rootline_hostile_scalar_values_are_never_rendered_as_telegram_html():
    packet=rootline(); packet["current_power"]={key:"<b>oops</b>" for key in
        ("battery_soc_pct","solar_power_w","load_power_w","grid_power_w")}
    packet["battery_policy"]={"governing_reserve_soc_pct":"<i>bad</i>","absolute_floor_soc_pct":"<u>bad</u>"}
    answer=compose_rootline(packet)
    assert "<b>oops</b>" not in answer and "<i>bad</i>" not in answer and "<u>bad</u>" not in answer
    assert answer.count("Unavailable") == 5


def test_conversational_rootline_uses_lifecycle_truth_and_hides_backend_tokens():
    packet = rootline("Recommend")
    packet["recommendations"][0].update({
        "status": "Recommend", "reason": "now_after_fresh_execution_revalidation"})
    packet["recommendations"][1].update({
        "status": "Recommend", "reason": "now_after_fresh_execution_revalidation"})
    packet["irrigation_lifecycle"] = {
        "B12345": {"contract_version": "rootline_zone_lifecycle.v1",
            "zone_id": "B12345", "state": "Started", "reason": "execution_started",
            "next_action_owner": "ROOTLINE", "next_action": "claim exactly once"},
        "C12345": {"contract_version": "rootline_zone_lifecycle.v1",
            "zone_id": "C12345", "state": "Held", "reason": "safety_hold",
            "next_action_owner": "ROOTLINE", "next_action": "claim exactly once"},
    }

    answer = compose_rootline(packet)

    assert "<b>B Camp:</b> Currently running" in answer
    assert "<b>C Camp:</b> Not running" in answer
    assert "now_after_fresh_execution_revalidation" not in answer
    assert "Lifecycle:" not in answer and "claim exactly once" not in answer
    assert "ROOTLINE recommends now: Plan ready." in answer


def test_conversational_rootline_lifecycle_projection_is_recipient_localized():
    packet = rootline("Recommend")
    packet["recommendations"][0]["reason"] = "durable_zone_containment"
    packet["recommendations"][1]["reason"] = "now_after_fresh_execution_revalidation"
    packet["irrigation_lifecycle"] = {
        "B12345": {"contract_version": "rootline_zone_lifecycle.v1",
            "zone_id": "B12345", "state": "Failed", "reason": "contained",
            "next_action_owner": "ROOTLINE", "next_action": "reassess"},
        "C12345": {"contract_version": "rootline_zone_lifecycle.v1",
            "zone_id": "C12345", "state": "Recommended", "reason": "needs_water",
            "next_action_owner": "ROOTLINE", "next_action": "reassess"},
    }

    answer = compose_rootline(packet, language="af")

    assert "<b>B Kamp:</b> Lopie se uitkoms onbevestig — ROOTLINE ondersoek dit" in answer
    assert "Veilig teruggehou" not in answer and "Held safely" not in answer
    assert "<b>C Kamp:</b> Moet natgemaak word" in answer
    assert "ROOTLINE heroorweeg die plan outomaties." in answer
    assert "durable_zone_containment" not in answer
    assert "now_after_fresh_execution_revalidation" not in answer
    assert "Recommendation" not in answer and "Eligible" not in answer


def test_conversational_rootline_completed_label_requires_bound_off_evidence():
    packet = rootline("Recommend")
    packet["irrigation_lifecycle"] = {"B12345": {
        "contract_version": "rootline_zone_lifecycle.v1", "zone_id": "B12345",
        "state": "Completed", "reason": "record_completed",
        "next_action_owner": "ROOTLINE", "next_action": "reassess",
        "completion_evidence": {"zone_id": "C12345", "shutdown_verified": True,
            "objective_satisfied": True,
            "shutdown_evidence": {"authoritative": True, "state": "OFF"}}}}
    malformed = compose_rootline(packet)
    assert "<b>B Camp:</b> Not running" in malformed
    assert "off and verified" not in malformed

    packet["irrigation_lifecycle"]["B12345"]["completion_evidence"]["zone_id"] = "B12345"
    verified = compose_rootline(packet)
    assert "<b>B Camp:</b> Controller OFF verified" in verified

def test_manager_sections_and_afrikaans_layout_preserve_supported_facts():
    p=Provenance("herdmaster","R",("canonical",),NOW,1)
    items=(SpecialistWorkItem("w","w","herd","Pig 127 mortality record follow-up",
        "Owner reported dead; recording remains governed.","Review the retained mortality preview.","charl",
        WorkState.URGENT,Authority.ADVISORY,p,business_value=120),
        SpecialistWorkItem("m","m","herd","Prepare Mona and Mysikind",
        "Both remain Assumed Pregnant, not clinically confirmed.","Prepare proportionally.","charl",
        WorkState.DUE_TODAY,Authority.ADVISORY,p,business_value=100))
    brief=FamilyBrief(generated_at=NOW,queue=items,by_family_member={"charl":items},questions={},
        suppressed={},follow_ups=(),specialist_gaps={})
    answer=compose_manager_brief(brief,language="af")
    assert "Pig 127-sterfterekord" in answer and "breathing" not in answer.lower()
    assert "vermoedelik dragtig" in answer and "<b>Welsyn &amp; Kudde</b>" in answer
    assert "Oom Sakkie sal herbeoordeel" in answer

def test_production_shaped_afrikaans_brief_marks_dynamic_specialist_source_words():
    p=Provenance("herdmaster","ROUND-20260804",("canonical",),NOW,1)
    item=SpecialistWorkItem("prep","prep","herd","Prepare Mona and Mysikind and complete Monday weighing",
        "Mona and Mysikind remain Assumed Pregnant; farrowing range 22–26 August and preparation window 8–15 August.",
        "Weigh every current active/on-farm pig and prepare both farrowing areas.","charl",WorkState.DUE_TODAY,
        Authority.ADVISORY,p,business_value=100,genuine_question="Are both farrowing areas ready?",question_for="charl")
    brief=FamilyBrief(generated_at=NOW,queue=(item,),by_family_member={"charl":(item,)},
        questions={"charl":("Are both farrowing areas ready?",)},suppressed={},follow_ups=(),specialist_gaps={})
    answer=compose_manager_brief(brief,language="af")
    assert "Spesialisbewys (bronwoorde)" in answer
    assert "Bronitem (bronwoorde): Prepare Mona" in answer
    assert "Spesialisvraag (bronwoorde): Are both farrowing areas ready?" in answer
    assert answer.count("Are both farrowing areas ready?") == 1 and "Welsyn &amp; Kudde" in answer

def test_production_shaped_rootline_afrikaans_marks_every_dynamic_source_fragment():
    packet=rootline(); packet["overall_status"]="Dynamic specialist decision"
    packet["owner_brief"]={"recommend_now":"Dynamic specialist decision",
        "family_fact_needed":"Are the east tanks still half full?",
        "reassess":"When rain telemetry or storage evidence changes dynamically."}
    packet["recommendations"][0]["reason"]="A dynamic specialist reason with 17 mm uncertainty."
    packet["battery_policy"]["governing_reason"]="A dynamic reserve model selected 63 percent."
    answer=compose_rootline(packet,language="af")
    assert "Bronbesluit (bronwoorde): Dynamic specialist decision" in answer
    assert "A dynamic specialist reason" in answer
    assert "A dynamic reserve model" in answer
    assert "Spesialisvraag (bronwoorde): Are the east tanks" in answer
    assert "Spesialis se herbeoordeling (bronwoorde): When rain telemetry" in answer

def test_natural_grouped_weight_preview_is_one_confirmation_boundary():
    answer=compose_weight_preview([
        {"label":"Pig 11","pig_id":"PIG-2026-E88A","weight_kg":47.2},
        {"label":"Mona","pig_id":"PIG-2026-D050","weight_kg":118}],language="en")
    assert answer.count("kg")==2 and "Confirm this grouped preview" in answer
    assert "recorded" in answer and "Pig 11" in answer and "Mona" in answer
    assert "PIG-2026-" not in answer

def test_natural_grouped_weight_lines_resolve_canonically_without_repeating_known_date():
    pigs={"success":True,"pigs":[
        {"pig_id":"PIG-2026-E88A","tag_number":"11","status":"Active","on_farm":"Yes"},
        {"pig_id":"PIG-2026-D050","tag_number":"Mona","status":"Active","on_farm":"Yes"}]}
    def preflight(payload): return {"success":True,"accepted_count":2,"accepted_rows":payload["rows"]},200
    result=preview_grouped_herd_weights("Pig 11 47.2 kg, Mona 118 kg.",weight_date="2026-08-04",
        readiness=pigs,preflight=preflight)
    assert result["success"] is True and result["weight_date"]=="2026-08-04"
    assert [(row["pig_id"],row["weight_kg"]) for row in result["rows"]]==[
        ("PIG-2026-E88A",47.2),("PIG-2026-D050",118)]
    assert result["confirmation_required"] is True and result["writes_performed"] is False

def store():
    rows={}
    def action(kind,identity,payload):
        if kind == "load_unresolved":
            return {"contract_version":"rootline_operating_day_delivery_inventory.v1", "scope":{"kind":"operating_day","operating_date":payload["operating_date"],"complete":True}, "global_history":{"complete":True}, "historical_unresolved_identities":[], "historical_identity_proofs":{}, "complete": True, "packets": [v for v in rows.values()
                if v.get("delivery_state") in {"pending", "ambiguous"}
                and f'{v["owner_user_id"]}|{v["chat_id"]}' == identity]}
        if kind=="load_delivered":
            values=[v for v in rows.values() if v.get("delivery_state")=="delivered" and f'{v["owner_user_id"]}|{v["chat_id"]}'==identity]
            return values[-1] if values else None
        if kind=="load_identity": return rows.get(identity)
        if kind in {"claim_pending","record_observation"}:
            if identity in rows:return {"success":True,"created":False}
            rows[identity]=payload;return {"success":True,"created":True}
        if kind in {"mark_delivered","mark_ambiguous"}:
            rows[identity]={**rows[identity],**payload};return {"success":True}
    return rows,action

def test_automatic_reassessment_suppresses_unchanged_and_emits_one_material_change():
    rows,state=store()
    first=reassess_rootline(owner_user_id="42",chat_id="42",trigger="declared_time",
        specialist_loader=lambda:rootline(),state_store=state)
    assert rows[first["notification_identity"]]["zones"] == [
        {"zone_id":"A12345","decision":"Hold",
         "reason":"Complete current fixture evidence supports hold.",
         "planned_duration_minutes":None,"feasible_window":None,"lifecycle":{}},
        {"zone_id":"B12345","decision":"Hold",
         "reason":"Reserve is below the governing target.",
         "planned_duration_minutes":None,"feasible_window":None,"lifecycle":{}},
        {"zone_id":"C12345","decision":"Hold",
         "reason":"Fresh evidence supports this C Camp decision.",
         "planned_duration_minutes":None,"feasible_window":None,"lifecycle":{}},
        {"zone_id":"E12345","decision":"Hold",
         "reason":"Complete current fixture evidence supports hold.",
         "planned_duration_minutes":None,"feasible_window":None,"lifecycle":{}},
    ]
    assert rows[first["notification_identity"]]["operating_date"] == "2026-08-04"
    pending=reassess_rootline(owner_user_id="42",chat_id="42",trigger="declared_time",
        specialist_loader=lambda:rootline(),state_store=state)
    assert pending["notify_owner"] is True and pending["status"]=="rootline_reassessment_delivery_pending"
    record_reassessment_delivery(identity=first["notification_identity"],owner_user_id="42",chat_id="42",
        material_digest=first["material_digest"],delivery={"provider_delivery_confirmed":True,
        "provider_message_id":"7001","provider_timestamp":"2026-08-04T06:00:01Z"},state_store=state)
    unchanged=reassess_rootline(owner_user_id="42",chat_id="42",trigger="declared_time",
        specialist_loader=lambda:rootline(),state_store=state)
    changed=reassess_rootline(owner_user_id="42",chat_id="42",trigger="material_evidence_change",
        specialist_loader=lambda:rootline("Recommend"),state_store=state)
    record_reassessment_delivery(identity=changed["notification_identity"],owner_user_id="42",chat_id="42",
        material_digest=changed["material_digest"],delivery={"provider_delivery_confirmed":True,
        "provider_message_id":"7002"},state_store=state)
    replay=reassess_rootline(owner_user_id="42",chat_id="42",trigger="material_evidence_change",
        specialist_loader=lambda:rootline("Recommend"),state_store=state)
    assert first["notify_owner"] is True
    assert unchanged["notify_owner"] is False and unchanged["telegram_sends"]==0
    observations=[row for row in rows.values() if row.get("delivery_state")=="observation_only"]
    assert len(observations)==2
    assert changed["notify_owner"] is True and any(text in changed["answer"] for text in ("C Camp:</b> Needs watering", "C Camp:</b> Due; awaiting final checks"))
    assert replay["notify_owner"] is False and len(rows)==4
    assert all(item["hardware_commands"]==0 for item in (first,unchanged,changed,replay))


def test_later_result_generation_updates_observation_silently_when_material_is_stable():
    rows,state=store()
    first_packet=rootline()
    first_packet["next_reassessment"]={"trigger":"new_canonical_evidence",
        "at":"2026-08-04T10:40:14+02:00"}
    first=reassess_rootline(owner_user_id="42",chat_id="42",trigger="declared_time",
        specialist_loader=lambda:first_packet,state_store=state)
    record_reassessment_delivery(identity=first["notification_identity"],owner_user_id="42",chat_id="42",
        material_digest=first["material_digest"],delivery={"provider_delivery_confirmed":True,
        "provider_message_id":"7001"},operating_date=first["operating_date"],
        result_id=first["result_id"],evidence_generation=first["evidence_generation"],state_store=state)
    later_packet={**first_packet,"generation":"G2","result_id":"R2",
        "current_power":{**first_packet["current_power"],"battery_soc_pct":40},
        "next_reassessment":{"trigger":"new_canonical_evidence",
            "at":"2026-08-04T10:40:41+02:00"}}
    changed=reassess_rootline(owner_user_id="42",chat_id="42",trigger="declared_time",
        specialist_loader=lambda:later_packet,state_store=state)
    assert changed["status"]=="rootline_reassessment_unchanged"
    assert changed["notify_owner"] is False and changed["telegram_sends"]==0
    assert any(row.get("result_id") == "R2" and row.get("delivery_state") == "observation_only"
               for row in rows.values())


def test_hidden_specialist_churn_does_not_repeat_the_same_owner_water_plan():
    rows, state = store()
    first_packet = rootline("Recommend")
    first_packet["next_reassessment"] = {
        "trigger": "new_canonical_evidence", "at": "2026-08-04T10:00:00+02:00"}
    first = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: first_packet, state_store=state)
    record_reassessment_delivery(identity=first["notification_identity"], owner_user_id="42",
        chat_id="42", material_digest=first["material_digest"],
        delivery={"provider_delivery_confirmed": True, "provider_message_id": "7001"},
        operating_date=first["operating_date"], result_id=first["result_id"],
        evidence_generation=first["evidence_generation"], state_store=state)

    later_packet = rootline("Recommend")
    later_packet.update({"overall_status": "Internal auxiliary state changed",
                         "generation": "G2", "result_id": "R2"})
    later_packet["recommendations"][2].update(
        {"status": "Recommend", "reason": "Borehole telemetry changed."})
    later_packet["recommendations"][3].update(
        {"status": "Hold", "reason": "Mixer evidence changed."})
    later_packet["next_reassessment"] = {
        "trigger": "new_canonical_evidence", "at": "2026-08-04T10:15:00+02:00"}

    unchanged = reassess_rootline(owner_user_id="42", chat_id="42",
        trigger="declared_time", specialist_loader=lambda: later_packet, state_store=state)

    assert unchanged["status"] == "rootline_reassessment_unchanged"
    assert unchanged["notify_owner"] is False
    assert unchanged["telegram_sends"] == 0


def test_owner_visible_zone_change_still_emits_one_successor_plan():
    rows, state = store()
    first_packet = rootline("Hold")
    first = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: first_packet, state_store=state)
    record_reassessment_delivery(identity=first["notification_identity"], owner_user_id="42",
        chat_id="42", material_digest=first["material_digest"],
        delivery={"provider_delivery_confirmed": True, "provider_message_id": "7001"},
        operating_date=first["operating_date"], result_id=first["result_id"],
        evidence_generation=first["evidence_generation"], state_store=state)

    changed_packet = rootline("Recommend")
    changed = reassess_rootline(owner_user_id="42", chat_id="42",
        trigger="material_evidence_change", specialist_loader=lambda: changed_packet,
        state_store=state)

    assert changed["status"] == "rootline_reassessment_changed"
    assert changed["notify_owner"] is True
    assert any(text in changed["answer"] for text in ("C Camp:</b> Needs watering", "C Camp:</b> Due; awaiting final checks"))


def test_legacy_digest_cutover_uses_exact_stable_owner_plan_and_stays_silent():
    rows, state = store()
    first_packet = rootline("Recommend")
    first_packet["next_reassessment"] = {
        "trigger": "new_canonical_evidence", "at": "2026-08-04T10:00:00+02:00"}
    first = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: first_packet, state_store=state)
    record_reassessment_delivery(identity=first["notification_identity"], owner_user_id="42",
        chat_id="42", material_digest="legacy-digest-before-semantic-fix",
        delivery={"provider_delivery_confirmed": True, "provider_message_id": "7001"},
        operating_date=first["operating_date"], result_id=first["result_id"],
        evidence_generation=first["evidence_generation"], state_store=state)
    later = {**first_packet, "generation": "G2", "result_id": "R2",
        "next_reassessment": {"trigger": "new_canonical_evidence",
                              "at": "2026-08-04T10:15:00+02:00"}}

    unchanged = reassess_rootline(owner_user_id="42", chat_id="42",
        trigger="declared_time", specialist_loader=lambda: later, state_store=state)

    assert unchanged["status"] == "rootline_reassessment_unchanged"
    assert unchanged["notify_owner"] is False and unchanged["telegram_sends"] == 0


def test_digest_cutover_never_suppresses_wrong_recipient_date_or_changed_question():
    from modules.oom_sakkie.rootline_daily_presentation import compose_daily_rootline_plan
    current = rootline("Recommend")
    current["operating_date"] = "2026-08-24"
    prior = {"identity": "PRIOR", "owner_user_id": "42", "chat_id": "42",
        "operating_date": "2026-08-23", "delivery_state": "delivered",
        "provider_message_id": "7001", "material_digest": "legacy",
        "answer": compose_daily_rootline_plan(current)}
    rows, base = store()
    calls = []
    def state(action, identity, payload):
        if action == "load_delivered": return prior
        return base(action, identity, payload)
    wrong_date = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: current, state_store=state)
    assert wrong_date["notify_owner"] is True

    prior["operating_date"] = "2026-08-24"
    changed = {**current, "owner_brief": {**current["owner_brief"],
        "family_fact_needed": "Is the tank empty?"}}
    changed_question = reassess_rootline(owner_user_id="42", chat_id="42",
        trigger="declared_time", specialist_loader=lambda: changed, state_store=state)
    assert changed_question["notify_owner"] is True


def test_internal_reason_churn_is_silent_but_verified_completion_is_material():
    rows, state = store()
    first_packet = rootline("Recommend")
    first_packet["recommendations"][1]["reason"] = "now_after_fresh_execution_revalidation"
    first_packet["irrigation_lifecycle"] = {"C12345": {
        "contract_version": "rootline_zone_lifecycle.v1", "zone_id": "C12345",
        "state": "Eligible", "reason": "now_after_fresh_execution_revalidation",
        "next_action_owner": "ROOTLINE", "next_action": "claim exactly once"}}
    # Deliver the first daily plan without manufacturing an owner question;
    # later internal reason changes must still stay quiet.
    first = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: first_packet, state_store=state)
    assert first["status"] == "rootline_reassessment_changed"
    assert first["notify_owner"] is True
    record_reassessment_delivery(identity=first["notification_identity"], owner_user_id="42",
        chat_id="42", material_digest=first["material_digest"],
        delivery={"provider_delivery_confirmed": True, "provider_message_id": "7001"},
        operating_date=first["operating_date"], state_store=state)
    churn = {**first_packet, "result_id": "R2", "generation": "G2",
        "recommendations": [dict(row) for row in first_packet["recommendations"]]}
    churn["recommendations"][1]["reason"] = "durable_zone_containment"
    quiet = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: churn, state_store=state)
    assert quiet["status"] == "rootline_reassessment_unchanged"
    assert quiet["notify_owner"] is False
    completed = {**churn, "result_id": "R3", "generation": "G3",
        "irrigation_lifecycle": {"C12345": {
            "contract_version": "rootline_zone_lifecycle.v1", "zone_id": "C12345",
            "state": "Completed", "reason": "record_completed",
            "next_action_owner": "ROOTLINE", "next_action": "reassess",
            "completion_evidence": {"zone_id": "C12345", "shutdown_verified": True,
                "objective_satisfied": True,
                "shutdown_evidence": {"authoritative": True, "state": "OFF"}}}}}
    changed = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: completed, state_store=state)
    assert changed["status"] == "rootline_reassessment_changed"
    assert "Controller OFF verified" in changed["answer"]


def test_meaningful_owner_reason_change_is_material_with_same_decision():
    rows, state = store()
    first_packet = rootline()
    first = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: first_packet, state_store=state)
    record_reassessment_delivery(identity=first["notification_identity"], owner_user_id="42",
        chat_id="42", material_digest=first["material_digest"],
        delivery={"provider_delivery_confirmed": True, "provider_message_id": "7001"},
        operating_date=first["operating_date"], state_store=state)
    changed_packet = {**first_packet, "result_id": "R2", "generation": "G2",
        "recommendations": [dict(row) for row in first_packet["recommendations"]]}
    changed_packet["recommendations"][0]["reason"] = (
        "Fresh observed rain means B Camp does not need another segment today.")
    changed = reassess_rootline(owner_user_id="42", chat_id="42", trigger="declared_time",
        specialist_loader=lambda: changed_packet, state_store=state)
    assert changed["status"] == "rootline_reassessment_changed"
    assert changed["notify_owner"] is True
    assert "Fresh observed rain" in changed["answer"]


def test_fixed_reassessment_deadline_change_remains_material():
    rows,state=store()
    first_packet=rootline()
    first_packet["next_reassessment"]={"trigger":"bounded_forecast_rain_check",
        "at":"2026-08-04T11:00:00+02:00"}
    first=reassess_rootline(owner_user_id="42",chat_id="42",trigger="declared_time",
        specialist_loader=lambda:first_packet,state_store=state)
    record_reassessment_delivery(identity=first["notification_identity"],owner_user_id="42",chat_id="42",
        material_digest=first["material_digest"],delivery={"provider_delivery_confirmed":True,
        "provider_message_id":"7001"},state_store=state)
    changed_packet={**first_packet,"next_reassessment":{
        "trigger":"bounded_forecast_rain_check","at":"2026-08-04T11:30:00+02:00"}}
    changed=reassess_rootline(owner_user_id="42",chat_id="42",trigger="material_evidence_change",
        specialist_loader=lambda:changed_packet,state_store=state)
    assert changed["status"]=="rootline_reassessment_changed"
    assert changed["notify_owner"] is True

def test_reassessment_is_owner_scoped_and_ambiguous_delivery_never_becomes_unchanged():
    rows,state=store()
    a=reassess_rootline(owner_user_id="42",chat_id="42",trigger="declared_time",specialist_loader=lambda:rootline(),state_store=state)
    b=reassess_rootline(owner_user_id="43",chat_id="43",trigger="declared_time",specialist_loader=lambda:rootline(),state_store=state)
    assert a["notification_identity"] != b["notification_identity"] and b["notify_owner"] is True
    record_reassessment_delivery(identity=a["notification_identity"],owner_user_id="42",chat_id="42",
        material_digest=a["material_digest"],delivery={"provider_delivery_ambiguous":True},state_store=state)
    again=reassess_rootline(owner_user_id="42",chat_id="42",trigger="declared_time",specialist_loader=lambda:rootline(),state_store=state)
    assert again["status"]=="rootline_reassessment_delivery_ambiguous" and again["notify_owner"] is False
