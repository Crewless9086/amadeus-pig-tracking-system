import unittest
from datetime import datetime

from modules.telemetry.rootline_specialist_result import (
    FORECAST_RAIN_MAX_DELAY_MINUTES,
    RECOMMENDATION_IDS,
    RESULT_AUTHORITY,
    build_rootline_specialist_result,
    project_water_energy_plan,
    reconsider_rootline_forecast_hold,
)


NOW = datetime.fromisoformat("2026-07-29T12:00:00+02:00")


def evidence(**overrides):
    base = {
        "power": {
            "observed_at": "2026-07-29T11:58:00+02:00",
            "stale_after_minutes": 15,
            "battery_soc_pct": 75,
            "solar_power_w": 3500,
            "load_power_w": 900,
            "grid_power_w": 0,
        },
        "weather": {
            "observed_at": "2026-07-29T11:58:00+02:00",
            "stale_after_minutes": 30,
            "rain_rate_mm_h": 0,
            "rain_today_mm": 0,
            "rain_today_unchanged": True,
            "dry_interval_minutes": 30,
            "fresh_readings_during_dry_interval": 2,
            "temperature_c": 24,
            "wind_speed_kmh": 8,
        },
        "forecast": {
            "observed_at": "2026-07-29T11:00:00+02:00",
            "stale_after_minutes": 360,
            "days": [{"rain_sum_mm": 0, "rain_probability_max_pct": 10}],
        },
        "tanks": {
            "storage_reported_count": 4,
            "reservoir_reported_count": 8,
            "storage_state": "OK",
            "reservoir_state": "OK",
            "observed_at": "2026-07-29T10:00:00+02:00",
            "reporter": "owner:family",
            "source": "oom_sakkie_owner",
        },
        "water_demand": {"status": "needed"},
        "irrigation": {
            "zones": [
                {"zone_id": "B12345", "recommendation": "Recommend"},
                {"zone_id": "C12345", "recommendation": "Hold"},
            ]
        },
        "history": {"status": "Available", "confidence": "medium"},
    }
    base.update(overrides)
    return base


class RootlineSpecialistResultTests(unittest.TestCase):
    def build(self, now=NOW, **changes):
        return build_rootline_specialist_result(
            evidence(**changes), "2026-07-29", now=now
        )

    def recommendation(self, result, subject):
        return next(
            item for item in result["recommendations"]
            if item["subject"] == subject
        )

    def test_contract_identity_freshness_provenance_and_complete_subjects(self):
        result = self.build()
        self.assertTrue(result["result_id"].startswith("ROOTLINE-RESULT-20260729-"))
        self.assertEqual(result["evidence"]["freshness"]["power"], "fresh")
        self.assertEqual(
            result["evidence"]["provenance"]["forecast"],
            "caller_supplied_canonical_shaped_forecast_read_model",
        )
        self.assertEqual(
            tuple(item["subject"] for item in result["recommendations"]),
            RECOMMENDATION_IDS,
        )
        self.assertNotEqual(result["current_local_weather"], result["forecast"])
        self.assertFalse(result["current_local_weather"]["is_forecast"])
        self.assertFalse(result["forecast"]["is_current_local_weather"])

    def test_actual_builder_prefers_current_execution_over_historical_completion(self):
        history = {"zones": {"B12345": {"events": [{
            "qualifies_as_completed_watering": True, "shutdown_verified": True,
            "verified_runtime_minutes": 59.9833}], "latest_execution": {
                "action": "mark_active", "state": "Active",
                "execution_id": "ROOTLINE-EXECUTION-CURRENT"}},
            "C12345": {"events": []}}}
        result = self.build(irrigation_history=history)
        self.assertEqual(result["irrigation_lifecycle"]["B12345"]["state"], "Started")
        text = __import__("modules.oom_sakkie.rootline_daily_presentation", fromlist=[
            "compose_daily_rootline_plan"]).compose_daily_rootline_plan(result)
        self.assertIn("B Camp:</b> Currently running", text)
        self.assertNotIn("Lifecycle:", text)
        self.assertNotIn("59.9833 minutes", text)

    def test_current_four_camp_plan_reaches_typed_observation_with_e_lifecycle(self):
        from modules.oom_sakkie.rootline_reassessment_lifecycle import _typed_zone_projection
        from modules.telemetry.rootline_timed_control import timed_control_scope
        from modules.telemetry.rootline_water_energy_plan import build_water_energy_plan
        from tests.test_rootline_scheduled_planner import NOW as current_time, payload

        _, advisor = payload(current_time)
        current_evidence = {
            "weather": {"observed_at": current_time.isoformat(), "rain_rate_mm_h": 0},
            "irrigation": {
                "source": "rootline_daily_advisor",
                "advisor_generated_at": current_time.isoformat(),
                "advisor_operating_date": current_time.date().isoformat(),
                "zones": advisor["zones"],
                "adaptive_management": {"enabled": True, "zones": [
                    {"zone_id": row["zone_id"]} for row in advisor["zones"]]},
            },
            "irrigation_history": {"status": "Available", "zones": {
                row["zone_id"]: {
                    "planning_epoch_start": current_time.isoformat(),
                    "epoch_complete_through": current_time.isoformat(),
                    "complete_through": current_time.isoformat(), "events": [],
                } for row in advisor["zones"]}},
        }
        with timed_control_scope({"ROOTLINE_TIMED_CONTROL_ENABLED": "true"}):
            plan = build_water_energy_plan(current_evidence, now=current_time)
            result = build_rootline_specialist_result(current_evidence, now=current_time)
            e_task = next(row for row in plan["candidate_tasks"]
                          if row["task_id"] == "irrigation_E12345")
            e_camp = self.recommendation(result, "E12345")
            self.assertEqual(e_camp["status"], "Recommend")
            self.assertEqual(e_camp["reason"], e_task["reason"])
            self.assertEqual(e_camp["planned_duration_minutes"], 120)
            self.assertEqual(e_camp["preferred_window"], e_task["preferred_window"])
            self.assertIn("zone_operating_policy", e_camp["supported_by"])
            rows = _typed_zone_projection(result)
            self.assertEqual([row["zone_id"] for row in rows],
                             ["A12345", "B12345", "C12345", "E12345"])
            self.assertEqual(rows[-1]["decision"], "Run")
            self.assertEqual(rows[-1]["lifecycle"]["state"], "Recommended")
            current_evidence["irrigation_history"]["zones"]["E12345"]["latest_execution"] = {
                "action": "mark_active", "state": "Active", "execution_id": "SYNTHETIC-E-ACTIVE",
            }
            active = build_rootline_specialist_result(current_evidence, now=current_time)
        self.assertEqual(_typed_zone_projection(active)[-1]["lifecycle"]["state"], "Started")
        for packet in (result, active):
            self.assertTrue(all(value is False for value in packet["authority"].values()))
            self.assertEqual(packet["outcome_separation"]["water_flow"], "Unavailable")
            for row in packet["recommendations"]:
                for key in ("command_authority", "hardware_control", "schedule_mutation", "workflow_activation"):
                    self.assertFalse(row[key])

    def test_persisted_e_plan_retains_status_timing_cadence_and_typed_observation(self):
        from modules.oom_sakkie.rootline_reassessment_lifecycle import _typed_zone_projection

        for status, decision, lifecycle in (("Recommend", "Run", "Recommended"),
                                             ("Hold", "Hold", "Held")):
            with self.subTest(status=status):
                plan = {
                    "success": True, "operating_date": "2026-11-16", "evidence_generation": "E-PLAN",
                    "candidate_tasks": [{
                        "task_id": "irrigation_E12345", "recommendation": status,
                        "reason": "Current canonical E decision.", "preferred_window": "next_due_time",
                        "planned_start_at": "2026-11-16T14:00:00+02:00", "planned_duration_minutes": 120,
                        "weekly_cadence": {"target_days_per_week": 4}, "actuation_blocked": True,
                    }],
                }
                result = project_water_energy_plan(plan, now=NOW)
                e_camp = self.recommendation(result, "E12345")
                self.assertEqual(e_camp["status"], status)
                self.assertEqual(e_camp["planned_start_at"], "2026-11-16T14:00:00+02:00")
                self.assertEqual(e_camp["weekly_cadence"]["target_days_per_week"], 4)
                row = _typed_zone_projection(result)[-1]
                self.assertEqual(row["zone_id"], "E12345")
                self.assertEqual(row["decision"], decision)
                self.assertEqual(row["reason"], "Current canonical E decision.")
                self.assertEqual(row["planned_duration_minutes"], 120)
                self.assertEqual(row["feasible_window"], "next_due_time")
                self.assertEqual(row["lifecycle"]["state"], lifecycle)
                self.assertTrue(all(value is False for value in result["authority"].values()))
                self.assertFalse(e_camp["hardware_control"])

    def test_missing_e_task_is_visible_as_unknown_without_invented_timing(self):
        for result in (self.build(), project_water_energy_plan({
                "success": True, "operating_date": "2026-11-16", "candidate_tasks": []}, now=NOW)):
            e_camp = self.recommendation(result, "E12345")
            self.assertEqual(e_camp["status"], "Needs Data")
            self.assertIsNone(e_camp["planned_duration_minutes"])
            self.assertIsNone(e_camp["planned_start_at"])
            self.assertEqual(result["irrigation_lifecycle"]["E12345"]["state"], "Held")
            self.assertFalse(e_camp["hardware_control"])

    def test_plan_projection_retains_timing_cadence_and_recovery(self):
        plan = {
            "success": True,
            "operating_date": "2026-08-01",
            "evidence_generation": "ABC123",
            "evidence_observed_at": "2026-08-01T12:40:00+00:00",
            "current_power": {"status": "fresh"},
            "forecast": {"status": "stale"},
            "tank_evidence": {"status": "fresh"},
            "candidate_tasks": [{
                "task_id": "irrigation_B12345",
                "recommendation": "Recommend",
                "reason": "Dated owner candidate.",
                "preferred_window": "15:00 SAST",
                "planned_start_at": "15:00 SAST",
                "planned_duration_minutes": 120,
                "weekly_cadence": {
                    "target_days_per_week": 4,
                    "completed_days_last_7_days": None,
                },
                "recommendation_source": "owner_confirmed_ROOTLINE_policy_20260801",
                "advisory_plan_supported": True,
                "actuation_blocked": True,
            }],
            "reassessment": {
                "next_time_or_trigger": "15:00 SAST",
                "triggers": ["observed_rain"],
            },
            "recovery_handling": "Reconsider at the next suitable window; no command replay.",
        }
        result = project_water_energy_plan(plan, now=NOW)
        b_camp = self.recommendation(result, "B12345")
        self.assertEqual(b_camp["planned_start_at"], "15:00 SAST")
        self.assertEqual(b_camp["planned_duration_minutes"], 120)
        self.assertEqual(b_camp["weekly_cadence"]["target_days_per_week"], 4)
        self.assertTrue(b_camp["actuation_blocked"])
        self.assertEqual(result["next_reassessment"]["at"], "15:00 SAST")
        self.assertIn("no command replay", result["next_reassessment"]["recovery_if_window_is_missed"])

    def test_fresh_and_stale_power_and_conflict_are_localized(self):
        fresh = self.build()
        self.assertEqual(fresh["current_power"]["status"], "fresh")
        stale = self.build(power=evidence()["power"] | {
            "observed_at": "2026-07-29T10:00:00+02:00"
        })
        self.assertEqual(stale["current_power"]["status"], "stale")
        self.assertTrue(stale["recommendations"])
        conflict = self.build(power=evidence()["power"] | {"conflicting": True})
        self.assertEqual(conflict["current_power"]["status"], "conflicting")
        self.assertTrue(conflict["recommendations"])

    def test_weather_and_forecast_remain_separate_and_missing_is_local(self):
        result = self.build(forecast={})
        self.assertEqual(result["forecast"]["status"], "Unavailable")
        self.assertEqual(result["current_local_weather"]["status"], "fresh")
        self.assertEqual(
            self.recommendation(result, "B12345")["status"], "Hold"
        )










    def test_battery_reserve_bands_and_absolute_floor(self):
        sunny = self.build()
        self.assertEqual(sunny["battery_policy"]["governing_reserve_soc_pct"], 63)
        poor = self.build(forecast=evidence()["forecast"] | {
            "days": [{"rain_sum_mm": 8, "rain_probability_max_pct": 80}]
        })
        self.assertEqual(poor["battery_policy"]["governing_reserve_soc_pct"], 70)
        low = self.build(power=evidence()["power"] | {"battery_soc_pct": 39})
        self.assertTrue(low["battery_policy"]["below_absolute_floor"])
        self.assertEqual(low["battery_policy"]["absolute_floor_soc_pct"], 40)
        self.assertEqual(
            low["battery_policy"]["provisional_working_reserve_soc_pct"], 50
        )

    def test_unknown_tanks_do_not_globally_block_supported_results(self):
        result = self.build(tanks={})
        self.assertEqual(result["water_observations"]["status"], "Unavailable")
        self.assertEqual(
            self.recommendation(result, "borehole")["status"], "Recommend"
        )
        self.assertTrue(result["current_power"]["battery_soc_pct"])
        self.assertEqual(result["owner_questions"], [])

    def test_transfer_pump_is_dependency_never_controllable(self):
        transfer = self.recommendation(self.build(), "solar_transfer_dependency")
        self.assertIn("not controllable", transfer["reason"])
        self.assertNotEqual(transfer["status"], "Recommend")
        self.assertNotIn(
            "solar_transfer_dependency", self.build()["owner_brief"]["recommend_now"]
        )
        self.assertFalse(transfer["command_authority"])
        self.assertFalse(transfer["hardware_control"])

    def test_fresh_dry_weather_cannot_override_current_typed_plan_hold(self):
        result = self.build()
        zone = self.recommendation(result, "B12345")
        self.assertEqual(zone["status"], "Hold")
        self.assertFalse(zone["command_authority"])

    def test_identity_is_stable_when_only_read_time_changes(self):
        first = self.build(now=NOW)
        second = self.build(
            now=datetime.fromisoformat("2026-07-29T12:01:00+02:00")
        )
        self.assertEqual(first["generation"], second["generation"])
        self.assertEqual(first["result_id"], second["result_id"])

    def test_water_emergency_outranks_grid_avoidance(self):
        result = self.build(
            power=evidence()["power"] | {"battery_soc_pct": 42, "solar_power_w": 1499},
            water_demand={"status": "urgent"},
        )
        borehole = self.recommendation(result, "borehole")
        self.assertEqual(borehole["status"], "Recommend")
        self.assertIn("continuity", borehole["reason"].lower())

    def test_standing_supply_is_separate_from_discretionary_reserve(self):
        stale_forecast = evidence()["forecast"] | {
            "observed_at": "2026-07-29T04:00:00+02:00",
        }
        result = self.build(
            power=evidence()["power"] | {"battery_soc_pct": 73, "solar_power_w": 1499},
            forecast=stale_forecast,
            tanks=evidence()["tanks"] | {
                "storage_reported_count": 3.75,
                "reservoir_reported_count": 9,
                "storage_state": "OK",
                "reservoir_state": "OK",
            },
            water_demand={"status": "needed", "urgency": "not_urgent"},
        )
        self.assertEqual(result["battery_policy"]["governing_reserve_soc_pct"], 70)
        self.assertEqual(
            self.recommendation(result, "borehole")["status"],
            "Recommend",
        )
        self.assertEqual(result["forecast"]["status"], "stale")


    def test_stale_forecast_cannot_create_forecast_rain_hold(self):
        stale_wet = evidence()["forecast"] | {
            "observed_at": "2026-07-29T04:00:00+02:00",
            "days": [{"rain_sum_mm": 8, "rain_probability_max_pct": 80}],
        }
        result = self.build(forecast=stale_wet)
        self.assertEqual(result["forecast"]["status"], "stale")
        self.assertNotEqual(
            result["next_reassessment"]["trigger"],
            "bounded_forecast_rain_check",
        )



    def test_zero_hardware_authority_and_physical_claims(self):
        result = self.build()
        self.assertTrue(all(value is False for value in RESULT_AUTHORITY.values()))
        self.assertEqual(result["outcome_separation"]["water_flow"], "Unavailable")
        self.assertEqual(
            result["outcome_separation"]["delivered_volume"], "Unavailable"
        )
        for recommendation in result["recommendations"]:
            self.assertFalse(recommendation["command_authority"])
            self.assertFalse(recommendation["hardware_control"])
            self.assertFalse(recommendation["schedule_mutation"])
            self.assertFalse(recommendation["workflow_activation"])

    def test_owner_brief_has_action_reason_reassessment_and_one_fact(self):
        result = self.build(tanks={})
        brief = result["owner_brief"]
        self.assertIn("recommend_now", brief)
        self.assertTrue(brief["why"])
        self.assertIn(" at ", brief["reassess"])
        self.assertNotIn("LOW, OK or FULL", brief["family_fact_needed"])
        self.assertFalse(any(question.get("fact") == "current_tank_observation"
                             for question in result["owner_questions"]))


    def test_hybrid_solar_reference_preserves_existing_forecast_weather_and_storage_handling(self):
        # The10December successor removes only the household-PV veto. Existing
        # forecast/water evidence and command/outcome separation remain independent.
        for weather in ({}, evidence()["weather"], evidence()["weather"] | {
                "rain_rate_mm_h":3,"rain_today_mm":20},evidence()["weather"] | {"conflicting":True}):
            for tanks in ({},evidence()["tanks"],evidence()["tanks"] | {"storage_state":"FULL","storage_reported_count":5}):
                with self.subTest(weather=weather,tanks=tanks):
                    result=self.build(weather=weather,tanks=tanks,forecast=evidence()["forecast"] | {"days":[{"rain_sum_mm":20,"rain_probability_max_pct":100}]})
                    borehole=self.recommendation(result,"borehole")
                    reference=self.build(weather=weather,tanks=tanks,power=evidence()["power"] | {"solar_power_w":1499},forecast=evidence()["forecast"] | {"days":[{"rain_sum_mm":20,"rain_probability_max_pct":100}]})
                    baseline=self.recommendation(reference,"borehole")
                    self.assertEqual(borehole["status"],baseline["status"])
                    self.assertEqual(borehole["reason"],baseline["reason"])
                    self.assertNotIn("AC backup OFF",borehole["reason"])
                    self.assertFalse(borehole["command_authority"])
                    self.assertFalse(borehole["hardware_control"])
                    self.assertFalse(borehole["schedule_mutation"])
                    self.assertEqual(result["outcome_separation"]["water_flow"],"Unavailable")
                    self.assertEqual(result["next_reassessment"]["trigger"],reference["next_reassessment"]["trigger"])
                    if weather.get("rain_rate_mm_h",0)>0:
                        self.assertIn("rain and safety stops take priority",borehole["reason"])
                        self.assertIn("advisory assessment",borehole["reason"])
                        self.assertIn("operating eligibility and actual pumping remain unverified",borehole["reason"])

    def test_retained_forecast_hold_is_reassessed_under_current_supply_policy(self):
        previous=self.build()
        self.recommendation(previous,"borehole")["status"]="Hold"
        previous["next_reassessment"]={"trigger":"bounded_forecast_rain_check",
            "at":"2026-07-29T13:00:00+02:00"}
        for weather in ({}, evidence()["weather"] | {"rain_rate_mm_h":2},
                evidence()["weather"] | {"no_visible_rain_confirmed":True,
                    "visible_rain_source":"arbitrary_client", "conflicting":True}):
            with self.subTest(weather=weather):
                result=reconsider_rootline_forecast_hold(previous,evidence(weather=weather),
                    now=datetime.fromisoformat("2026-07-29T13:01:00+02:00"))
                self.assertEqual(self.recommendation(result,"borehole")["status"],"Recommend")
                self.assertTrue(result["follow_up"]["prior_forecast_hold"])
                self.assertEqual(result["follow_up"]["forecast_hold_deadline"],"2026-07-29T13:00:00+02:00")
                self.assertTrue(all(value is False for value in result["authority"].values()))

if __name__ == "__main__":
    unittest.main()
