"""Existing gateway regression for input-header flaps and finite grid diagnostics."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from modules.oom_sakkie.rootline_reassessment_lifecycle import _owner_plan_fingerprint
from modules.oom_sakkie.automatic_reassessment_scheduler import _managed_outcomes
from modules.telemetry.power_service import _build_power_alert_candidates
from modules.telemetry.rootline_owner_auxiliary_policy import owner_injection_policy
from tests.test_rootline_notice105 import value, gateway, proof, NOW
from tests.test_oom_sakkie_rootline_reassessment_delivery import memory_store


def five_minute_plan():
    result = value()
    programme = owner_injection_policy({"devices": {"injection": {"fields": {
        "pulse_minutes": 5, "pulses_per_60_minutes": 2,
        "inject_camp_a": True, "inject_camp_b": True,
        "inject_camp_c": True, "inject_camp_e": True}}}}, now=NOW)
    result["irrigation_auxiliary_tasks"] = [{"device_type": "fertilizer_injection_valve",
        "configured_program": programme}]
    result["control_check"] = proof(result)
    return result


@pytest.mark.parametrize("language", ["en", "af"])
def test_header_input_flaps_keep_one_full_plan_and_current_injection_settings(language):
    rows, store = memory_store(); sent = []; base = five_minute_plan()
    from modules.telemetry.rootline_input_health import CONTRACT
    first, code = gateway(store, sent, base, language)
    assert code == 200 and first["notification_kind"] == "plan"
    original = deepcopy(rows[first["notification_identity"]])
    for index, (weather, power, forecast) in enumerate([
            ("unavailable", "unavailable", "available_fallback"),
            ("available", "available", "available_fallback"),
            ("available", "available", "acquisition_unconfirmed"),
            ("unavailable", "available", "failed"),
            ("available", "available", "pending"),
            ("available", "available", "available_fallback")]):
        current = deepcopy(base)
        current.update(result_id="R" + str(index), generation="G" + str(index))
        current["control_check"] = proof(current)
        current["forecast"] = {"source": {"provider": "weatherapi"}}
        current["input_health"] = {"contract": CONTRACT, "status": "partial", "inputs": {
            "weather": {"state": weather}, "power": {"state": power},
            "forecast": {"state": forecast, "operating_date": "2026-12-06"}}}
        outcome, code = gateway(store, sent, current, language)
        assert code == 200 and outcome["telegram_sends"] == 0
    assert len(sent) == 1 and rows[first["notification_identity"]] == original
    assert "5 min" in original["answer"]


@pytest.mark.parametrize("language", ["en", "af"])
def test_health_flaps_do_not_hide_new_plan_or_control_incident(language):
    rows, store = memory_store(); sent = []; base = five_minute_plan()
    first, _ = gateway(store, sent, base, language)
    changed = deepcopy(base)
    changed["irrigation_auxiliary_tasks"][0]["configured_program"] = owner_injection_policy(
        {"devices": {"injection": {"fields": {"pulse_minutes": 4}}}}, now=NOW)
    full, code = gateway(store, sent, changed, language)
    assert code == 200 and full["notification_kind"] == "plan" and len(sent) == 2
    incident, code = gateway(store, sent, {**changed, "control_observation": "unverified"}, language)
    assert code == 200 and incident["notification_kind"] == "control_incident" and len(sent) == 3
    recovery, code = gateway(store, sent, changed, language)
    assert code == 200 and recovery["notification_kind"] == "control_recovery" and len(sent) == 4


def historical_answer(header="", zone="Not due today; 2 days remaining this week"):
    # Rendered shape captured on9Dec; no owner identity or provider receipt copied.
    return ("<b>🌿 ROOTLINE · Today's plan</b>\nWed 9ᵗʰ, Dec 2026\n\n" +
        (header + "\n\n" if header else "") +
        "\n".join(f"• <b>{camp} Camp:</b> {zone}" for camp in "ABCE") +
        "\nConfigured injection: 5 min, 2 per hour, camps A/B/C/E; subject to eligible irrigation.")


@pytest.mark.parametrize("header", [
    "Current local weather readings are unavailable. Current battery, solar and grid conditions are unavailable.",
    'The forecast for 09 Dec is available from <a href="https://www.weatherapi.com/">WeatherAPI.com</a> (backup).',
    'The nightly forecast for 10 Dec is unconfirmed. Forecast by <a href="https://www.weatherapi.com/">WeatherAPI.com</a>.',
])
def test_historical_packet_headers_compare_as_same_watering_schedule(header):
    assert _owner_plan_fingerprint(historical_answer(header)) == _owner_plan_fingerprint(historical_answer())


def test_unknown_header_and_real_zone_safety_text_stay_material():
    baseline = _owner_plan_fingerprint(historical_answer())
    assert _owner_plan_fingerprint(historical_answer("Unexpected shutdown outcome: isolate the pump.")) != baseline
    assert _owner_plan_fingerprint(historical_answer(zone="Current local weather readings are unavailable.")) != baseline
    assert _owner_plan_fingerprint(historical_answer(zone="Programme running — ON accepted")) != baseline


def test_old_ambiguous_health_header_is_not_bypassed_by_neutral_schedule():
    rows, store = memory_store(); sent = []; base = five_minute_plan()
    first, _ = gateway(store, sent, base)
    old = deepcopy(rows[first["notification_identity"]])
    old.update(identity="OLD-AMBIGUOUS", delivery_state="ambiguous")
    old["owner_schedule_answer"] = old["owner_schedule_answer"].replace(
        "\n\n", "\n\nCurrent local weather readings are unavailable.\n\n", 1)
    rows[old["identity"]] = old
    out, code = gateway(store, sent, base)
    assert code == 202 and out["status"] == "rootline_reassessment_delivery_ambiguous"
    assert len(sent) == 1 and rows[old["identity"]] == old


@pytest.mark.parametrize("watts,active,import_expected", [
    (-176, True, False), (-500, False, False), (0, True, False),
    (100, True, False), (101, False, True), (1500, True, True),
])
def test_measured_export_is_never_grid_consumption(watts, active, import_expected):
    now = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    row = ("sunsynk-main-inverter", "Inverter", 15, now, 80, watts, 0, active, False)
    alerts = _build_power_alert_candidates(row, now)
    grid = [alert for alert in alerts if alert["alert_type"] == "POWER_GRID_ACTIVE"]
    assert bool(grid) is import_expected
    if grid:
        assert "being used" in grid[0]["message"] and grid[0]["details"]["grid_power_w"] == watts


def test_active_grid_without_measurement_does_not_claim_consumption():
    now = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    row = ("sunsynk-main-inverter", "Inverter", 15, now, 30, None, 1000, True, True)
    alerts = _build_power_alert_candidates(row, now)
    grid = next(alert for alert in alerts if alert["alert_type"] == "POWER_GRID_ACTIVE")
    assert "unconfirmed" in grid["message"] and "being used" not in grid["message"]
    assert {alert["alert_type"] for alert in alerts} >= {"POWER_BATTERY_LOW", "POWER_GENERATOR_ACTIVE"}


def test_eskom_failure_diagnostics_survive_scheduler_without_provider_payloads():
    value = {"managed_device": "rootline", "status": "managed_devices_advanced", "eskom": {
        "status": "eskom_evidence_or_persistence_unavailable", "failure_stage": "history_load",
        "readback_status": "eskom_tuya_access_refused",
        "current_failure": {"cause_type": "QueryCanceled", "sqlstate": "57014",
            "store_action": "load_eskom_events", "message": "SECRET provider text"},
        "decision": {"eskom_requested_state": "OFF", "eskom_fresh": True,
            "eskom_on_soc_pct": 30, "eskom_off_soc_pct": 35, "secret": "SECRET"}}}
    eskom = next(row for row in _managed_outcomes(value) if row["managed_device"] == "eskom")
    assert eskom["failure_stage"] == "history_load"
    assert eskom["readback_status"] == "eskom_tuya_access_refused"
    assert eskom["current_failure"] == {"cause_type": "QueryCanceled", "sqlstate": "57014", "store_action": "load_eskom_events"}
    assert eskom["decision"] == {"eskom_requested_state": "OFF", "eskom_fresh": True,
        "eskom_on_soc_pct": 30, "eskom_off_soc_pct": 35}
    assert "SECRET" not in str(eskom)


def test_eskom_malformed_diagnostic_values_are_not_promoted():
    eskom = _managed_outcomes({"managed_device": "eskom", "status": "held", "failure_stage": {},
        "readback_status": "PRIVATE provider response", "decision": {"eskom_requested_state": {},
            "eskom_fresh": 1, "eskom_on_soc_pct": True, "eskom_off_soc_pct": float("nan")}})[0]
    assert set(eskom) == {"managed_device", "status", "error_type"}


@pytest.mark.parametrize("status", ["eskom_switch_readback_unproven", "eskom_switch_readback_verified",
    "eskom_readback_in_progress", "eskom_tuya_plan_renewal_required", "eskom_tuya_access_refused",
    "eskom_readback_configuration_required", "eskom_readback_unavailable"])
def test_existing_eskom_adapter_and_cache_statuses_survive_closed_projection(status):
    result = _managed_outcomes({"managed_device": "rootline", "eskom": {
        "status": "eskom_readback_poll_deferred", "readback_status": status}})
    assert next(row for row in result if row["managed_device"] == "eskom")["readback_status"] == status


# This is an observation-only duplicate-plan case, not pending-send recovery.
def _confirmed_pending_duplicate116():
    import hashlib
    rows, store = memory_store(); sent = []; current = five_minute_plan()
    first, http = gateway(store, sent, current)
    assert http == 200 and first["notification_kind"] == "plan"
    confirmed = rows[first["notification_identity"]]
    pending = deepcopy(confirmed)
    pending.update(delivery_state="pending", confirmed_predecessor_identity=confirmed["identity"],
        owner_plan_fingerprint_version="rootline_owner_plan_semantics.v4")
    pending.pop("provider_message_id", None)
    binding = "|".join(("notice105", pending["owner_user_id"], pending["chat_id"],
        pending["operating_date"], pending["language"], "plan", pending["owner_schedule_fingerprint"],
        "confirmed", confirmed["identity"]))
    pending["identity"] = "OOM-ROOTLINE-REASSESS-" + hashlib.sha256(binding.encode()).hexdigest()[:24].upper()
    rows[pending["identity"]] = pending
    return rows, store, sent, current, confirmed, pending


def test116_confirmed_equivalent_pending_is_zero_send_without_history_reconciliation():
    rows, store, sent, current, confirmed, pending = _confirmed_pending_duplicate116()
    before = deepcopy(rows)
    for _ in range(2):
        out, http = gateway(store, sent, current)
        assert http == 200 and out["status"] == "rootline_reassessment_unchanged"
        assert out["telegram_sends"] == out["hardware_commands"] == 0
        assert out["notify_owner"] is False
        assert pending["identity"] in out["unresolved_delivery_identities"]
        assert len(sent) == 1
        assert all(rows[key] == row for key, row in before.items())


@pytest.mark.parametrize("fault", ["missing_check", "stale_check", "future_check", "wrong_result_check",
    "unconfirmed_check", "pending_check", "pending_language", "pending_material", "pending_day",
    "pending_predecessor", "pending_kind", "pending_version", "pending_schedule_version",
    "delivered_material", "delivered_language", "delivered_kind", "delivered_version",
    "provider_missing", "provider_boolean", "provider_whitespace", "ambiguous", "multiple",
    "distinct_ambiguous", "distinct_incident", "delivered_day", "delivered_owner", "delivered_chat",
    "pending_version_list", "pending_version_dict", "delivered_version_list", "delivered_version_dict",
    "pending_check_list", "pending_check_dict"])
def test116_zero_send_equivalence_does_not_override_unproven_or_changed_binding(fault):
    from datetime import timedelta
    rows, store, sent, current, confirmed, pending = _confirmed_pending_duplicate116()
    if fault == "missing_check": current.pop("control_check")
    elif fault == "stale_check": current["control_check"]["observed_at"] = (NOW-timedelta(seconds=301)).isoformat()
    elif fault == "future_check": current["control_check"]["observed_at"] = (NOW+timedelta(seconds=1)).isoformat()
    elif fault == "wrong_result_check": current["control_check"]["result_id"] = "ANOTHER"
    elif fault == "unconfirmed_check": current["control_observation"] = "unverified"
    elif fault == "pending_check": pending["control_check_state"] = "unknown"
    elif fault == "pending_language": pending["language"] = "af"
    elif fault == "pending_material": pending["material_digest"] = "0"*64
    elif fault == "pending_day": pending["operating_date"] = ""
    elif fault == "pending_predecessor": pending["confirmed_predecessor_identity"] = "UNPROVEN"
    elif fault == "pending_kind": pending["notification_kind"] = "control_incident"
    elif fault == "pending_version": pending["owner_plan_fingerprint_version"] = "unknown"
    elif fault == "pending_schedule_version": pending["owner_schedule_version"] = "unknown"
    elif fault == "pending_version_list": pending["owner_plan_fingerprint_version"] = []
    elif fault == "pending_version_dict": pending["owner_plan_fingerprint_version"] = {}
    elif fault == "delivered_version_list": confirmed["owner_plan_fingerprint_version"] = []
    elif fault == "delivered_version_dict": confirmed["owner_plan_fingerprint_version"] = {}
    elif fault == "pending_check_list": pending["control_check_state"] = []
    elif fault == "pending_check_dict": pending["control_check_state"] = {}
    elif fault == "delivered_day": confirmed["operating_date"] = "2026-12-04"
    elif fault == "delivered_owner": confirmed["owner_user_id"] = "FOREIGN"
    elif fault == "delivered_chat": confirmed["chat_id"] = "FOREIGN"
    elif fault == "delivered_material": confirmed["material_digest"] = "0"*64
    elif fault == "delivered_language": confirmed["language"] = "af"
    elif fault == "delivered_kind": confirmed["notification_kind"] = "control_recovery"
    elif fault == "delivered_version": confirmed["owner_plan_fingerprint_version"] = "unknown"
    elif fault == "provider_missing": confirmed.pop("provider_message_id")
    elif fault == "provider_boolean": confirmed["provider_message_id"] = True
    elif fault == "provider_whitespace": confirmed["provider_message_id"] = " "
    elif fault == "ambiguous": pending["delivery_state"] = "ambiguous"
    elif fault == "multiple":
        second = deepcopy(pending); second["identity"] += "-SECOND"; rows[second["identity"]] = second
    if fault in {"distinct_ambiguous", "distinct_incident"}:
        second = deepcopy(pending); second["identity"] += "-DISTINCT"
        second["owner_schedule_answer"] += "\nA different plan remains unresolved."
        if fault == "distinct_ambiguous": second["delivery_state"] = "ambiguous"
        else: second["notification_kind"] = "control_incident"
        rows[second["identity"]] = second
    before = deepcopy(rows)
    from modules.oom_sakkie.rootline_reassessment_lifecycle import reassess_rootline
    out = reassess_rootline(owner_user_id=pending["owner_user_id"], chat_id=pending["chat_id"],
        trigger="offline_duplicate_regression", specialist_loader=lambda:deepcopy(current),
        state_store=store, language="en", now=NOW)
    assert out["status"] != "rootline_reassessment_unchanged"
    assert out["telegram_sends"] == out["hardware_commands"] == 0 and len(sent) == 1
    assert all(rows[key] == row for key, row in before.items())
