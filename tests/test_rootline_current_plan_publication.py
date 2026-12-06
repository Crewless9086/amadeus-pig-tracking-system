from datetime import datetime
from unittest import mock

import pytest

from modules.telemetry.rootline_specialist_result import refresh_current_rootline_specialist_result
from modules.telemetry.rootline_water_energy_plan import _append_program_readback


NOW = datetime.fromisoformat("2026-08-17T20:00:00+02:00")
DAY = "2026-08-17"
ACTOR = "OOM_SAKKIE_ROOTLINE_SCHEDULER"


def plan():
    return {"success": True, "plan_id": "ROOTLINE-WEP-20260817",
            "operating_date": DAY, "generation": 2, "evidence_sha256": "a" * 64,
            "evidence_observed_at": NOW.isoformat()}


def test_scheduler_projects_the_revised_persisted_programme_with_same_evidence():
    evidence = {"power": {}, "weather": {}, "forecast": {}, "tanks": {}}
    saved = {**plan(), "generation": 1}
    persisted = plan()
    with mock.patch("modules.telemetry.rootline_specialist_result.read_current_water_energy_evidence",
                    return_value=(evidence, DAY, NOW)), \
         mock.patch("modules.telemetry.rootline_water_energy_plan.ensure_saved_daily_program",
                    return_value=(saved, 200)) as ensure, \
         mock.patch("modules.telemetry.rootline_water_energy_plan.revise_program_remainder",
                    return_value=(persisted, 201)) as revise, \
         mock.patch("modules.telemetry.rootline_specialist_result.project_water_energy_plan",
                    return_value={"success": True, "result_id": "ROOTLINE-RESULT-1"}) as project, \
         mock.patch("modules.telemetry.rootline_specialist_result._with_provider_availability",
                    side_effect=lambda result, **kwargs: result):
        result = refresh_current_rootline_specialist_result(now=NOW, database_url="db")
    ensure.assert_called_once_with(DAY, database_url="db", now=NOW,
                                   actor_identity=ACTOR, _replace_history=True)
    revise.assert_called_once_with(saved, evidence, now=NOW, database_url="db",
                                   actor_identity=ACTOR)
    project.assert_called_once_with(persisted, now=NOW)
    assert result["canonical_plan"] == {
        key: persisted[key] for key in
        ("plan_id", "generation", "evidence_sha256", "evidence_observed_at")
    }


def test_publication_reads_back_the_written_identity_on_the_same_connection():
    candidate = plan()
    written = {**candidate, "created": True, "superseded_generation": 1}
    current = dict(candidate)
    connection = object()
    with mock.patch("modules.telemetry.rootline_water_energy_plan.append_water_energy_plan",
                    return_value=(written, 201)) as append, \
         mock.patch("modules.telemetry.rootline_water_energy_plan.get_current_water_energy_plan",
                    return_value=(current, 200)) as readback:
        result, status = _append_program_readback(candidate, ACTOR, "db", connection)
    append.assert_called_once_with(candidate, ACTOR, "db", connection=connection)
    readback.assert_called_once_with(DAY, "db", connection=connection)
    assert status == 201 and result["generation"] == 2
    assert result["created"] is True and result["superseded_generation"] == 1


@pytest.mark.parametrize("field,value", [
    ("plan_id", "ROOTLINE-WEP-OTHER"),
    ("generation", 3),
    ("evidence_sha256", "b" * 64),
])
def test_publication_refuses_mismatched_canonical_readback(field, value):
    candidate = plan()
    with mock.patch("modules.telemetry.rootline_water_energy_plan.append_water_energy_plan",
                    return_value=(candidate, 201)), \
         mock.patch("modules.telemetry.rootline_water_energy_plan.get_current_water_energy_plan",
                    return_value=({**candidate, field: value}, 200)):
        with pytest.raises(RuntimeError, match="daily_program_readback_mismatch"):
            _append_program_readback(candidate, ACTOR, "db", object())


def test_scheduler_does_not_project_a_failed_programme_revision():
    with mock.patch("modules.telemetry.rootline_specialist_result.read_current_water_energy_evidence",
                    return_value=({}, DAY, NOW)), \
         mock.patch("modules.telemetry.rootline_water_energy_plan.ensure_saved_daily_program",
                    return_value=(plan(), 200)), \
         mock.patch("modules.telemetry.rootline_water_energy_plan.revise_program_remainder",
                    return_value=({"success": False,
                                   "status": "daily_program_revision_unavailable"}, 503)), \
         mock.patch("modules.telemetry.rootline_specialist_result.project_water_energy_plan") as project, \
         mock.patch("modules.telemetry.rootline_specialist_result._with_provider_availability",
                    side_effect=lambda result, **kwargs: result):
        result = refresh_current_rootline_specialist_result(now=NOW, database_url="db")
    project.assert_not_called()
    assert result["success"] is False
    assert result["reason"] == "daily_program_revision_unavailable"
