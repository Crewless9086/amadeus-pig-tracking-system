"""Real existing append/readback rail in the dedicated disposable database."""
from copy import deepcopy
import pytest
from tests.test_rootline_command_mode_postgres import schema, db, connect, URL
from tests.test_rootline_closed_fertilizer_summary import history, project
pytestmark = pytest.mark.skipif(not URL, reason="dedicated synthetic database required")

def test_exact_summary_replay_and_conflicting_payload(db):
    packet = project(history())[0]
    first = db("record_fertilizer_sequence_completed", packet)
    assert first["success"] is True and first["created"] is True
    replay = db("record_fertilizer_sequence_completed", packet)
    assert replay["success"] is True and replay["created"] is False
    changed = deepcopy(packet); changed["pulse_count"] = 3
    conflict = db("record_fertilizer_sequence_completed", changed)
    assert conflict["success"] is False
    with connect() as c:
        rows = c.execute("select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where chatwoot_conversation_id=%s", (packet["execution_id"],)).fetchall()
    assert len(rows) == 1 and rows[0][0]["pulse_count"] == 2


def test_existing_legacy_receipt_readback_suppresses_terminal_reappend(db):
    from tests.test_rootline_closed_fertilizer_summary import legacy_completion
    rows = history(); legacy = legacy_completion(rows)
    assert db("record_fertilizer_sequence_completed", legacy)["success"] is True
    with connect() as c:
        stored = c.execute("select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where chatwoot_conversation_id=%s",
            (legacy["execution_id"],)).fetchall()
    assert len(stored) == 1
    assert project(rows+[stored[0][0]]) == []
    assert project(rows+[stored[0][0]]) == []
    with connect() as c:
        after = c.execute("select review_json->'rootline_execution' from public.sam_live_stock_conversation_review_events where chatwoot_conversation_id=%s",
            (legacy["execution_id"],)).fetchall()
    assert after == stored
