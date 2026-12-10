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
