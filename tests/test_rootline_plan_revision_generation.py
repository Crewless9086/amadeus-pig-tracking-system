"""Real SQL CAS generation read preserves full conflict results and locks."""
from copy import deepcopy
import pytest
from psycopg import sql
from tests.test_rootline_reporting_read_efficiency import database, program, NOW, URL, pg_connect
from modules.telemetry import rootline_water_energy_plan as plan

@pytest.mark.parametrize("state", ["match", "conflict", "missing", "invalid_saved", "bool_saved", "none_saved"])
def test_generation_only_normal_path_and_full_original_fallback(database, monkeypatch, state):
    saved, facts = program()
    saved["recent_irrigation_history"] = {"large": "history"*10000}
    database.save(saved)
    initial, _ = plan.get_current_water_energy_plan(NOW.date(), URL)
    if state == "conflict":
        newer = deepcopy(saved); newer["recent_irrigation_history"] = {"newer": "full conflict proof"}
        database.save(newer, generation=2)
    elif state == "missing":
        with pg_connect() as c:
            c.execute(sql.SQL("delete from {}.rootline_water_energy_plan_generations").format(sql.Identifier(database.schema)))
    elif state in {"invalid_saved", "bool_saved", "none_saved"}:
        initial["generation"] = {"invalid_saved": "1", "bool_saved": True, "none_saved": None}[state]
    database.metrics["queries"].clear(); database.metrics["bytes"] = 0
    appended = []
    def append(candidate, actor, url, connection):
        appended.append(candidate)
        return {"success": True, "append_readback_sentinel": True}, 200
    monkeypatch.setattr(plan, "_append_program_readback", append)
    with database.factory() as connection:
        result, status = plan.revise_program_remainder(initial, facts, now=NOW, database_url=URL, connection=connection)
    queries = database.metrics["queries"]
    assert "pg_advisory_xact_lock" in queries[0]
    assert queries[1].lstrip().startswith("select g.generation")
    assert "plan_json" not in queries[1]
    if state == "match":
        assert len(queries) == 2 and len(appended) == 1
        assert result["append_readback_sentinel"] and database.metrics["bytes"] < 100
    else:
        assert len(queries) == 3 and "g.plan_json" in queries[-1]
        if state == "bool_saved":
            # Preserve the original comparison only after the full fallback.
            assert len(appended)==1 and result["append_readback_sentinel"]
            return
        assert not appended
        if state == "conflict":
            assert result["generation"] == 2
            assert result["recent_irrigation_history"] == {"newer": "full conflict proof"}
        elif state == "missing":
            assert result["status"] == "no_current_water_energy_plan"
        else:
            assert result["generation"] == 1 and result["recent_irrigation_history"] == saved["recent_irrigation_history"]
    assert status == 200
