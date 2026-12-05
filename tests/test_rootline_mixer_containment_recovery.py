"""The containment projection must use the canonical recovered OFF proof."""
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
import pytest
from tests.test_rootline_mixer_reservations import NOW, event, recovered_command_chain
from modules.telemetry import rootline_irrigation_execution_store as store
from modules.telemetry import rootline_mixer_reservations as mixer


class Cursor:
    def __init__(self, holds):
        self.holds = holds
        self.clock = False
        self.statements = []

    def execute(self, sql, params=None):
        assert sql.strip().lower().startswith("select")
        self.statements.append((sql, params))
        self.clock = "clock_timestamp()" in sql

    def fetchall(self):
        return [(row,) for row in self.holds]

    def fetchone(self):
        assert self.clock
        return (NOW,)


def recovered(attempts=15):
    rows = recovered_command_chain(attempts=attempts)
    active = next(row for row in rows if row["action"] == "mark_auxiliary_active")
    held = event("contain_auxiliary_device", {**active,
        "reason": "off_command_failed_or_unknown", "shutdown_verified": False,
        "command_duty_closed": False})
    rows.insert(6, held)
    return rows


def projection(rows, *, holds=None, device=mixer.DEVICE):
    if holds is None:
        holds = [row for row in rows if row["action"] == "contain_auxiliary_device"]
    cursor = Cursor(holds)
    with patch.object(store, "_managed_edge_rows", side_effect=lambda c, key:
            [row for row in rows if row.get("execution_id") == key]):
        result = store._auxiliary_containment_state(cursor, device)
    assert all(sql.strip().lower().startswith("select") for sql, _ in cursor.statements)
    return result


@pytest.mark.parametrize("attempts", [2, 3, 15, 20])
def test_recovered_automatic_hold_resolves_without_mutation_refund_or_credit(attempts):
    rows = recovered(attempts)
    original = deepcopy(rows)
    before = mixer.project_mixer_sessions(rows, now=NOW)
    result = projection(rows)
    assert result == {"contained": False, "resolution_evidence": rows[-1]}
    assert mixer.project_mixer_sessions(rows, now=NOW) == before
    assert before["session_history_valid"]
    assert before["session_reserved_microseconds"] == 600_000_000
    assert before["known_residual_microseconds"] == 0
    assert before["command_accounted_microseconds"] == 0
    assert rows == original


@pytest.mark.parametrize("defect", ["manual_off", "manual_isolation", "manual_reason",
    "wrong_hold_device", "wrong_hold_channel", "wrong_hold_identity", "wrong_hold_class",
    "duplicate_hold", "late_hold", "early_hold", "missing_terminal", "duplicate_terminal",
    "bad_terminal_hash", "missing_off", "wrong_off_key", "unknown_off", "wrong_off_device",
    "wrong_off_channel", "on_instead_of_off", "bad_receipt_hash", "wrong_order",
    "missing_retry", "duplicate_retry", "earlier_accepted", "wrong_attempt", "future_off"])
def test_unsafe_or_ambiguous_chains_keep_the_hold(defect):
    rows = recovered()
    hold = rows[6]
    terminal = rows[-1]
    outcome = rows[-2]
    if defect == "manual_off": hold["manual_off_active"] = True
    elif defect == "manual_isolation": hold["manual_isolation_active"] = True
    elif defect == "manual_reason": hold["reason"] = "manual_isolation"
    elif defect == "wrong_hold_device": hold["device_id"] = "OTHER"
    elif defect == "wrong_hold_channel": hold["channel"] = 1
    elif defect == "wrong_hold_identity": hold["execution_id"] = "OTHER"
    elif defect == "wrong_hold_class": hold["device_type"] = "fertilizer_injection"
    elif defect == "duplicate_hold": rows.insert(7, deepcopy(hold))
    elif defect == "late_hold": rows.append(rows.pop(6))
    elif defect == "early_hold": rows.insert(0, rows.pop(6))
    elif defect == "missing_terminal": rows.remove(terminal)
    elif defect == "duplicate_terminal": rows.append(deepcopy(terminal))
    elif defect == "bad_terminal_hash": terminal["event_id"] = "FORGED"
    elif defect == "missing_off": rows.remove(outcome)
    elif defect == "wrong_off_key": outcome["outcome"]["idempotency_key"] = "OTHER:OFF:15"
    elif defect == "unknown_off": outcome["outcome"]["accepted_unambiguous"] = False
    elif defect == "wrong_off_device": outcome["outcome"]["device_id"] = "OTHER"
    elif defect == "wrong_off_channel": outcome["outcome"]["channel"] = 1
    elif defect == "on_instead_of_off": outcome["outcome"]["requested_state"] = "ON"
    elif defect == "bad_receipt_hash": outcome["outcome"]["receipt_sha256"] = "FORGED"
    elif defect == "wrong_order": rows[-2], rows[-3] = rows[-3], rows[-2]
    elif defect == "missing_retry": del rows[4:6]
    elif defect == "duplicate_retry": rows.insert(5, deepcopy(rows[4]))
    elif defect == "earlier_accepted": rows[5]["outcome"]["accepted_unambiguous"] = True
    elif defect == "wrong_attempt": outcome["attempt"] = 16
    elif defect == "future_off": outcome["outcome"]["accepted_at"] = (NOW+timedelta(days=1)).isoformat()
    if defect != "bad_terminal_hash":
        rows = [event(row["action"], mixer._body(row)) for row in rows]
    before = deepcopy(rows)
    assert projection(rows)["contained"] is True
    assert rows == before


def test_exact_hold_object_must_be_present_in_canonical_history():
    rows = recovered()
    foreign = deepcopy(rows[6]); foreign["reason"] = "different_saved_hold"
    assert projection(rows, holds=[foreign])["contained"] is True


@pytest.mark.parametrize("position", [0, -1])
def test_separate_unresolved_execution_cannot_be_hidden_by_resolved_one(position):
    rows = recovered()
    other = event("contain_auxiliary_device", {**mixer._body(rows[6]),
        "execution_id": "OTHER-UNRESOLVED", "reason": "manual_isolation"})
    rows.insert(position, other)
    assert projection(rows) == {"contained": True, "evidence": other}


def test_recovered_mixer_proof_cannot_release_injection_hold():
    rows = recovered()
    with patch.object(mixer, "closed_recovered_command_session", side_effect=AssertionError("mixer-only")):
        assert projection(rows, device="FERTILIZER-INJECTION-CH1")["contained"] is True


@pytest.mark.parametrize("malformed", [None, [], "broken"])
def test_malformed_containment_envelope_remains_blocked(malformed):
    assert projection([], holds=[malformed]) == {"contained": True, "evidence": malformed}
