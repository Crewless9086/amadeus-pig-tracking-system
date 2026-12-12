"""Pure mixer admission from existing immutable execution events.

An accepted early stop can leave capacity in its original reservation. A new
execution consumes that capacity; neither the original claim nor its deadline
changes. Receipt precision is retained in integer microseconds. This projection
is advisory until the existing claim transaction repeats it under its locks.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from modules.telemetry.rootline_command_acceptance import (
    MODE, accepted, digest, duty_closed, moment, terminal_matches_rows)

CONTRACT = "rootline_mixer_reservation_session.v1"
DEVICE = "FERTILIZER-MIXER-CH2"
MICROSECOND = timedelta(microseconds=1)
SECOND = 1_000_000
DAY_CAP = 1800 * SECOND
SESSION_CAP = 6
_CLAIM = "claim_auxiliary_before_on"
_REQUIRED = (_CLAIM, "claim_auxiliary_dispatch", "record_auxiliary_on_outcome",
    "mark_auxiliary_active", "claim_auxiliary_off_attempt",
    "record_auxiliary_off_outcome", "record_auxiliary_completed")
_IMMUTABLE = ("execution_id", "eligibility_id", "eligibility_sha256", "consumption_key",
    "auxiliary_device_id", "device_type", "device_id", "channel", "claimed_at",
    "maximum_duration_seconds", "primary_stop_deadline", "stop_mode", "acceptance_mode",
    "batch_generation", "mixer_session")


def _micros(delta):
    return delta // MICROSECOND


def _body(row):
    return {key: value for key, value in row.items() if key not in {"action", "event_id"}}


def _canonical(row):
    from modules.telemetry.rootline_irrigation_execution_store import _event_id
    return (isinstance(row, dict) and isinstance(row.get("action"), str)
        and row.get("event_id") == _event_id(row["action"], _body(row)))


def _canonical_closed_chain(rows):
    selected = {}
    for action in _REQUIRED:
        matching = [row for row in rows if row.get("action") == action]
        if len(matching) != 1:
            return None
        selected[action] = matching[0]
    from modules.telemetry.rootline_irrigation_execution_store import _event_id
    for action, row in selected.items():
        if _canonical(row):
            continue
        # A supervisor resumes a stored Active row. The existing writer hashes
        # its inherited action/event_id before replacing them with this event's
        # identity. Validate that exact predecessor rather than relaxing hashes.
        active = selected["mark_auxiliary_active"]
        if (action != "record_auxiliary_completed" or row.get("event_id") != _event_id(action,
                {**_body(row), "action": active["action"], "event_id": active["event_id"]})):
            return None
    return selected


def closed_command_session(rows, *, now, _final_off_attempt=1):
    """Require one complete, unambiguous canonical command chain.

    completed_at historically uses the supervisor's pre-OFF clock snapshot.
    The validated receipt times, not that field or rounded accounting, measure
    the interval. Sparse OFF records deliberately carry only execution/attempt.
    """
    selected = _canonical_closed_chain(rows)
    if selected is None:
        return None
    claim = selected[_CLAIM]
    terminal = selected["record_auxiliary_completed"]
    duration = claim.get("maximum_duration_seconds")
    claimed = moment(claim.get("claimed_at"))
    deadline = moment(claim.get("primary_stop_deadline"))
    if (claim.get("auxiliary_device_id") != DEVICE or claim.get("device_type") != "fertilizer_mixer"
            or claim.get("device_id") != "100204d497" or type(claim.get("channel")) is not int
            or claim["channel"] != 2 or claim.get("acceptance_mode") != MODE
            or claim.get("stop_mode") != "scheduled" or claim.get("state") != "claimed"
            or type(claim.get("on_attempts")) is not int or claim["on_attempts"] != 0
            or type(duration) is not int or not 0 < duration <= 1800
            or claimed is None or deadline != claimed + timedelta(seconds=duration)
            or not duty_closed(terminal) or not terminal_matches_rows(terminal, rows)):
        return None
    if terminal.get("reason") in {"manual_isolation", "manual_off", "emergency_stop"}:
        return None
    for action in (_CLAIM, "claim_auxiliary_dispatch", "record_auxiliary_on_outcome",
                   "mark_auxiliary_active", "record_auxiliary_completed"):
        if any(selected[action].get(key) != claim.get(key) for key in _IMMUTABLE):
            return None
    if len({row.get("event_id") for row in selected.values()}) != len(selected):
        return None
    # The full history is ordered by canonical ingestion; an OFF barrier cannot
    # precede dispatch/activation, and an outcome cannot precede its barrier.
    positions = [rows.index(selected[action]) for action in _REQUIRED]
    if positions != sorted(positions):
        return None
    on = selected["record_auxiliary_on_outcome"].get("on_outcome")
    off_row = selected["record_auxiliary_off_outcome"]
    off = off_row.get("outcome")
    barrier = selected["claim_auxiliary_off_attempt"]
    if (not accepted(on, claim, "ON") or not accepted(off, claim, "OFF")
            or on != terminal.get("command_on_receipt")
            or on != selected["mark_auxiliary_active"].get("command_on_receipt")
            or off != terminal.get("command_off_receipt")
            or on.get("entity_id") != off.get("entity_id")
            or type(_final_off_attempt) is not int or _final_off_attempt < 1
            or type(barrier.get("attempt")) is not int or barrier["attempt"] != _final_off_attempt
            or off_row.get("attempt") != _final_off_attempt
            or off["idempotency_key"] != claim["execution_id"] + ":OFF:" + str(_final_off_attempt)
            or selected["mark_auxiliary_active"].get("on_attempts") != 1
            or selected["record_auxiliary_on_outcome"].get("on_attempts") != 1
            or terminal.get("on_attempts") != 1):
        return None
    start = moment(on["accepted_at"])
    stop = moment(off["accepted_at"])
    if not claimed <= moment(on["command_attempted_at"]) <= start < deadline:
        return None
    if not start <= moment(off["command_attempted_at"]) <= stop <= now:
        return None
    for row in rows:
        if (row.get("execution_id") != claim["execution_id"]
                or row.get("manual_isolation_active") is True or row.get("manual_off_active") is True
                or row.get("action") in {"contain_auxiliary_device", "record_auxiliary_exception",
                    "record_auxiliary_control_pulse_stopped", "record_auxiliary_startup_aborted",
                    "record_execution_not_dispatched"}
                or (row.get("command_on_receipt") is not None and row["command_on_receipt"] != on)
                or (row.get("command_off_receipt") is not None and row["command_off_receipt"] != off)):
            return None
    return {"claim": claim, "terminal": terminal, "elapsed_microseconds": _micros(stop-start),
        "stopped_at": stop, "started_at": start}


def closed_recovered_command_session(rows, *, now):
    """Resolve contiguous canonical OFF retries, without reusable allowance.

    Earlier unsuccessful/uncertain OFF requests make elapsed delivery unknown.
    A final accepted OFF can close the duty, but cannot refund its reservation.
    """
    barriers = [row for row in rows if row.get("action") == "claim_auxiliary_off_attempt"]
    outcomes = [row for row in rows if row.get("action") == "record_auxiliary_off_outcome"]
    count = len(barriers)
    if count < 2 or len(outcomes) != count:
        return None
    for number, (barrier, outcome) in enumerate(zip(barriers, outcomes), 1):
        if (type(barrier.get("attempt")) is not int or barrier["attempt"] != number
                or type(outcome.get("attempt")) is not int or outcome["attempt"] != number
                or not _canonical(barrier) or not _canonical(outcome)
                or not isinstance(outcome.get("outcome"), dict)
                or (number < count and outcome["outcome"].get("accepted_unambiguous") is True)):
            return None
    positions = [rows.index(row) for pair in zip(barriers, outcomes) for row in pair]
    if positions != sorted(positions):
        return None
    # Recovery continues beyond the initial three attempts. A final accepted
    # OFF may resolve only the exact automatic hold written after a failed OFF;
    # manual holds or any other obligation must remain blocking.
    allowed = set(_REQUIRED) | {"record_auxiliary_eligibility", "record_notification_delivery",
        "contain_auxiliary_device"}
    if any(row.get("action") not in allowed for row in rows):
        return None
    active_rows = [row for row in rows if row.get("action") == "mark_auxiliary_active"]
    if len(active_rows) != 1:
        return None
    active = active_rows[0]
    holds = [row for row in rows if row.get("action") == "contain_auxiliary_device"]
    if len(holds) > 1:
        return None
    from modules.telemetry.rootline_irrigation_execution_store import _event_id
    expected_hold = {**active, "reason": "off_command_failed_or_unknown",
        "shutdown_verified": False, "command_duty_closed": False}
    for hold in holds:
        position = rows.index(hold)
        preceding = next((row for row in reversed(rows[:position])
            if row.get("action") in {"claim_auxiliary_off_attempt", "record_auxiliary_off_outcome"}), None)
        if (_body(hold) != _body(expected_hold)
                or hold.get("event_id") != _event_id("contain_auxiliary_device", expected_hold)
                or not rows.index(active) < position < rows.index(barriers[-1])
                or preceding not in outcomes[:-1]):
            return None
    reduced = [row for row in rows if row not in barriers[:-1]+outcomes[:-1]+holds]
    proven = closed_command_session(reduced, now=now, _final_off_attempt=count)
    if proven is None:
        return None
    if proven["terminal"].get("controller_acceptance_required") is True:
        from modules.telemetry.rootline_command_acceptance import command_confirmed
        if (not command_confirmed(proven["terminal"].get("command_on_receipt"), proven["claim"], "ON")
                or not command_confirmed(proven["terminal"].get("command_off_receipt"), proven["claim"], "OFF")):
            return None
    active = next(row for row in reduced if row.get("action") == "mark_auxiliary_active")
    if positions[0] <= rows.index(active):
        return None
    identity = proven["claim"]["execution_id"]
    if any(row.get("execution_id") != identity for row in barriers+outcomes):
        return None
    for number, row in enumerate(outcomes[:-1], 1):
        outcome = row["outcome"]
        expected = {"device_id": proven["claim"]["device_id"], "channel": proven["claim"]["channel"],
            "requested_state": "OFF", "idempotency_key": identity+":OFF:"+str(number)}
        if any(key in outcome and outcome[key] != value for key, value in expected.items()):
            return None
        for key in ("command_attempted_at", "accepted_at"):
            if key in outcome:
                at = moment(outcome[key])
                if at is None or not proven["started_at"] <= at <= proven["stopped_at"]:
                    return None
    return {key: proven[key] for key in ("terminal", "started_at", "stopped_at")}


def closed_interrupted_command_session(rows, *, now):
    """Resolve interrupted startup without activation credit or a refund.

    The recovery writer resumes the claim, retaining its inherited hash identity
    and possibly zero ON attempts. Receipt chronology proves closure only.
    """
    from modules.telemetry.rootline_irrigation_execution_store import _event_id
    from modules.telemetry.rootline_command_acceptance import command_confirmed
    required = tuple(a for a in _REQUIRED if a != "mark_auxiliary_active")
    selected = {}
    for action in required:
        matches = [row for row in rows if row.get("action") == action]
        if len(matches) != 1:
            return None
        selected[action] = matches[0]
    claim, terminal = selected[_CLAIM], selected["record_auxiliary_completed"]
    for action, row in selected.items():
        if not _canonical(row) and (action != "record_auxiliary_completed"
                or row.get("event_id") != _event_id(action, {**_body(row),
                    "action": claim["action"], "event_id": claim["event_id"]})):
            return None
    duration = claim.get("maximum_duration_seconds")
    claimed, deadline = moment(claim.get("claimed_at")), moment(claim.get("primary_stop_deadline"))
    if (claim.get("auxiliary_device_id") != DEVICE or claim.get("device_type") != "fertilizer_mixer"
            or claim.get("device_id") != "100204d497" or type(claim.get("channel")) is not int
            or claim["channel"] != 2 or claim.get("acceptance_mode") != MODE
            or claim.get("stop_mode") != "scheduled" or claim.get("state") != "claimed"
            or type(claim.get("on_attempts")) is not int or claim["on_attempts"] != 0
            or type(duration) is not int or not 0 < duration <= 1800
            or claimed is None or deadline != claimed+timedelta(seconds=duration)
            or terminal.get("state") != "Completed"
            or terminal.get("reason") != "interrupted_start_or_invalid_deadline"
            or terminal.get("command_on_receipt") is not None
            or terminal.get("command_program_completed") is not False
            or terminal.get("controller_acceptance_required") is not True
            or terminal.get("control_completed") is not False
            or terminal.get("objective_satisfied") is not False
            or terminal.get("physical_outcome_verified") is not False
            or terminal.get("physical_state") != "Unverified"
            or any(type(terminal.get(key)) is not int or terminal[key] != 0 for key in
                ("commanded_runtime_seconds", "accounted_mixing_seconds", "verified_runtime_seconds"))
            or type(terminal.get("command_accounted_mixing_seconds")) is not int
            or terminal["command_accounted_mixing_seconds"] != 0
            or not duty_closed(terminal) or not terminal_matches_rows(terminal, rows)):
        return None
    for action in (_CLAIM, "claim_auxiliary_dispatch", "record_auxiliary_on_outcome", "record_auxiliary_completed"):
        if any(selected[action].get(key) != claim.get(key) for key in _IMMUTABLE):
            return None
    positions = [rows.index(selected[action]) for action in required]
    if positions != sorted(positions):
        return None
    on = selected["record_auxiliary_on_outcome"].get("on_outcome")
    off_row = selected["record_auxiliary_off_outcome"]
    off, barrier = off_row.get("outcome"), selected["claim_auxiliary_off_attempt"]
    if (not command_confirmed(on, claim, "ON") or not command_confirmed(off, claim, "OFF")
            or off != terminal.get("command_off_receipt") or on["entity_id"] != off["entity_id"]
            or type(barrier.get("attempt")) is not int or barrier["attempt"] != 1
            or type(off_row.get("attempt")) is not int or off_row["attempt"] != 1
            or off["idempotency_key"] != claim["execution_id"]+":OFF:1"
            or selected["record_auxiliary_on_outcome"].get("on_attempts") != 1
            or type(terminal.get("on_attempts")) is not int or terminal["on_attempts"] not in {0, 1}):
        return None
    start, stop = moment(on["accepted_at"]), moment(off["accepted_at"])
    if not claimed <= moment(on["command_attempted_at"]) <= start < deadline:
        return None
    if not start <= moment(off["command_attempted_at"]) <= stop <= now:
        return None
    allowed = set(required) | {"record_auxiliary_eligibility", "record_notification_delivery"}
    for row in rows:
        if (row.get("execution_id") != claim["execution_id"] or row.get("action") not in allowed
                or row.get("manual_isolation_active") is True or row.get("manual_off_active") is True
                or row.get("command_on_receipt") is not None
                or (row.get("command_off_receipt") is not None and row["command_off_receipt"] != off)):
            return None
    return {"terminal": terminal, "started_at": start, "stopped_at": stop}


def closed_no_send_command_session(rows, *, now):
    """Preserve an unused reservation after a proven unsent ON and fresh OFF.

    This is closure and zero consumption, not physical proof or permission to
    replay the consumed ON. A future child uses the existing continuation key.
    """
    from modules.telemetry.rootline_irrigation_execution_store import _no_send_preimage, _event_id, _local_mixer_no_dispatch_preimage
    from modules.telemetry.rootline_command_acceptance import command_confirmed
    claims = [row for row in rows if row.get("action") == _CLAIM]
    if len(claims) != 1:
        return None
    claim = claims[0]
    local = _local_mixer_no_dispatch_preimage([r for r in rows if r.get("action") != "record_auxiliary_completed"], claim.get("execution_id"))
    preimage = local or _no_send_preimage(rows, claim.get("execution_id"))
    if preimage is None:
        return None
    _, on_row = preimage
    on = on_row.get("on_outcome") or {}
    if local is None and on.get("status") != "home_assistant_command_not_sent":
        return None
    terminals = [row for row in rows if row.get("action") == "record_auxiliary_completed"]
    dispatches = [row for row in rows if row.get("action") == "claim_auxiliary_dispatch"]
    barriers = [row for row in rows if row.get("action") == "claim_auxiliary_off_attempt"]
    outcomes = [row for row in rows if row.get("action") == "record_auxiliary_off_outcome"]
    if len(terminals) != 1 or len(dispatches) != (0 if local is not None else 1) or not barriers or not outcomes:
        return None
    terminal, barrier, outcome = terminals[0], barriers[-1], outcomes[-1]
    off = outcome.get("outcome") or {}
    attempt = barrier.get("attempt")
    claimed = moment(claim.get("claimed_at")); duration = claim.get("maximum_duration_seconds")
    if (claim.get("auxiliary_device_id") != DEVICE or claim.get("device_type") != "fertilizer_mixer"
            or claim.get("device_id") != "100204d497" or type(claim.get("channel")) is not int or claim["channel"] != 2
            or claim.get("acceptance_mode") != MODE or claim.get("stop_mode") != "scheduled"
            or claim.get("state") != "claimed" or type(claim.get("on_attempts")) is not int or claim["on_attempts"] != 0
            or claimed is None or type(duration) is not int or not 0 < duration <= 600
            or moment(claim.get("primary_stop_deadline")) != claimed+timedelta(seconds=duration)
            or type(attempt) is not int or attempt < 1 or type(outcome.get("attempt")) is not int
            or outcome["attempt"] != attempt or off.get("idempotency_key") != claim["execution_id"]+":OFF:"+str(attempt)
            or not command_confirmed(off, claim, "OFF") or not terminal_matches_rows(terminal, rows)
            or terminal.get("command_off_receipt") != off or terminal.get("command_on_receipt") is not None
            or terminal.get("reason") != "interrupted_start_or_invalid_deadline"
            or (local is None and terminal.get("on_not_dispatched") is not True)
            or any(terminal.get(key) is not False for key in
                ("command_program_completed", "control_completed", "objective_satisfied", "physical_outcome_verified"))
            or any(type(terminal.get(key)) is not int or terminal[key] != 0 for key in
                ("commanded_runtime_seconds", "accounted_mixing_seconds", "verified_runtime_seconds", "command_accounted_mixing_seconds"))):
        return None
    allowed = {_CLAIM, "claim_auxiliary_dispatch", "record_auxiliary_on_outcome",
        "claim_auxiliary_off_attempt", "record_auxiliary_off_outcome", "contain_auxiliary_device",
        "record_auxiliary_completed", "record_auxiliary_eligibility", "record_notification_delivery"}
    for index, row in enumerate(rows):
        if row.get("action") == "record_notification_delivery" and row.get("manual_off_active") is not True and row.get("manual_isolation_active") is not True:
            continue
        if (row.get("execution_id") != claim["execution_id"] or row.get("action") not in allowed
                or any(key in row and row[key] != claim.get(key) for key in _IMMUTABLE)
                or row.get("manual_off_active") is True or row.get("manual_isolation_active") is True
                or row.get("command_on_receipt") is not None
                or (not _canonical(row) and (row.get("action") not in {"contain_auxiliary_device", "record_auxiliary_completed"} or row.get("event_id") != _event_id(
                    row["action"], {**_body(row), "action":claim["action"], "event_id":claim["event_id"]})))):
            return None
        carried_off = row.get("command_off_receipt")
        if carried_off is not None and (not isinstance(carried_off, dict) or not any(
                prior.get("action") == "record_auxiliary_off_outcome"
                and prior.get("outcome") == carried_off
                and type(prior.get("attempt")) is int and prior["attempt"] > 0
                and carried_off.get("idempotency_key") == claim["execution_id"]+":OFF:"+str(prior["attempt"])
                and command_confirmed(carried_off, claim, "OFF")
                for prior in rows[:index])):
            return None
    if any(any(row.get(key) != claim.get(key) for key in _IMMUTABLE)
            for row in (*dispatches, on_row, terminal)):
        return None
    positions = [rows.index(row) for row in (claim, *dispatches, on_row, barrier, outcome, terminal)]
    holds = [index for index, row in enumerate(rows) if row.get("action") == "contain_auxiliary_device"]
    obligations = [index for index, row in enumerate(rows)
        if row.get("action") in {"claim_auxiliary_off_attempt", "record_auxiliary_off_outcome"}]
    if (positions != sorted(set(positions)) or (holds and max(holds) >= rows.index(barrier))
            or max(obligations) != rows.index(outcome)
            or not claimed <= moment(off.get("command_attempted_at")) <= moment(off.get("accepted_at")) <= now):
        return None
    return {"terminal":terminal, "stopped_at":moment(off["accepted_at"])}


def closed_unknown_interrupted_session(rows, *, now):
    return _closed_unknown_interrupted_session(rows, now=now, injector=False)


def closed_injector_interrupted_session(rows, *, now):
    """Release only a proven closed ambiguous injector duty, never its pulse.

    The original consumption key/parent/policy remains spent. This proof permits
    final-OFF reconciliation and consumed-slot projection, never pulse credit.
    """
    return _closed_unknown_interrupted_session(rows, now=now, injector=True)


def _closed_unknown_interrupted_session(rows, *, now, injector):
    """Prove final OFF after consumed dispatch, never ON or mixing credit.

    The interrupted writer may have recorded an ambiguous ON or no ON outcome.
    Neither means the command was unsent. An earlier OFF barrier may likewise
    lack an outcome, but consumed dispatch and the final OFF must be proven.
    The entire claim-to-final-OFF interval remains conservatively chargeable;
    the consumed ON and reservation remainder can never be replayed/refunded.
    """
    from modules.telemetry.rootline_command_acceptance import command_confirmed, terminal as make_terminal
    from modules.telemetry.rootline_irrigation_execution_store import _event_id
    allowed = {_CLAIM, "claim_auxiliary_dispatch", "record_auxiliary_on_outcome",
        "claim_auxiliary_off_attempt", "record_auxiliary_off_outcome",
        "contain_auxiliary_device", "record_auxiliary_completed",
        "record_auxiliary_eligibility", "record_notification_delivery"}
    if not rows or any(not isinstance(row, dict) or row.get("action") not in allowed for row in rows):
        return None
    selected = {}
    for action in (_CLAIM, "claim_auxiliary_dispatch", "record_auxiliary_completed"):
        matches = [row for row in rows if row["action"] == action]
        if len(matches) != 1:
            return None
        selected[action] = matches[0]
    claim, dispatch, terminal = (selected[action] for action in
        (_CLAIM, "claim_auxiliary_dispatch", "record_auxiliary_completed"))
    on_rows = [row for row in rows if row["action"] == "record_auxiliary_on_outcome"]
    if len(on_rows) > 1:
        return None
    on_row = on_rows[0] if on_rows else None
    identity = claim.get("execution_id")
    claimed, deadline = moment(claim.get("claimed_at")), moment(claim.get("primary_stop_deadline"))
    duration = claim.get("maximum_duration_seconds")
    immutable = _IMMUTABLE
    if injector:
        from modules.telemetry.rootline_command_acceptance import injector_target_claim
        if (not injector_target_claim(claim) or claim.get("mixer_session") is not None
                or type(claim.get("pulse_number")) is not int or type(claim.get("phase_number")) is not int
                or any(row.get("injector_target") is not None for row in rows)):
            return None
        immutable += ("job_id", "job_sha256", "segment_identity", "zone_id", "zone_execution_id",
            "pulse_number", "phase_number", "injection_policy", "injector_timing_contract")
    if (not isinstance(identity, str) or not identity
            or claim.get("auxiliary_device_id") != ("FERTILIZER-INJECTION-CH1" if injector else DEVICE)
            or claim.get("device_type") != ("fertilizer_injection_valve" if injector else "fertilizer_mixer")
            or claim.get("device_id") != "100204d497" or type(claim.get("channel")) is not int
            or claim["channel"] != (1 if injector else 2)
            or claim.get("acceptance_mode") != MODE or claim.get("stop_mode") != "scheduled"
            or claim.get("state") != "claimed" or type(claim.get("on_attempts")) is not int or claim["on_attempts"] != 0
            or type(claim.get("off_attempts")) is not int or claim["off_attempts"] != 0
            or type(duration) is not int or not 0 < duration <= 1800
            or claimed is None or deadline != claimed+timedelta(seconds=duration)
            or any(row.get("execution_id") != identity or row.get("manual_off_active") is True
                or row.get("manual_isolation_active") is True or row.get("command_on_receipt") is not None for row in rows)
            or len({row.get("event_id") for row in rows}) != len(rows)):
        return None
    counts = [(dispatch, {"on_attempts":0,"off_attempts":0}),
        (terminal, {"on_attempts":0,"off_attempts":0,"commanded_runtime_seconds":0,
            "command_accounted_mixing_seconds":0,"accounted_mixing_seconds":0,"verified_runtime_seconds":0})]
    if on_row is not None:
        counts.append((on_row, {"on_attempts":1,"off_attempts":0}))
    if any(type(row.get(key)) is not int or row[key] != expected
            for row, fields in counts
            for key, expected in fields.items()):
        return None
    if any(terminal.get(key) is not expected for key, expected in {
            "command_duty_closed":True,"controller_acceptance_required":True,
            "shutdown_verified":False,"control_completed":False,"command_program_completed":False,
            "objective_satisfied":False,"physical_outcome_verified":False,"fertilizer_delivery_verified":False}.items()):
        return None
    if any(type(row.get(key)) is not type(claim.get(key)) or row.get(key) != claim.get(key)
            for row in (dispatch,terminal)+((on_row,) if on_row is not None else ()) for key in immutable):
        return None
    for row in rows:
        if any(key in row and row[key] is not False for key in ("manual_off_active", "manual_isolation_active")):
            return None
        if row["action"] not in {"record_auxiliary_completed", "record_notification_delivery"} and row.get("command_off_receipt") is not None:
            return None
        if row["action"] != "record_auxiliary_on_outcome" and row.get("on_outcome") is not None:
            return None
    if (not all(_canonical(row) for row in (claim, dispatch))
            or _body(dispatch) != _body(claim) or not rows.index(claim) < rows.index(dispatch)):
        return None
    attempted, last_on = claimed, dispatch
    if on_row is not None:
        on = on_row.get("on_outcome")
        if (not isinstance(on, dict) or on.get("status") != "provider_outcome_ambiguous"
            or on.get("provider_command_attempted") is not True or on.get("accepted_unambiguous") is not False
            or on.get("provider") != "home_assistant"
            or any(on.get(key) is not None for key in ("accepted_at", "receipt_sha256", "reported_confirmation", "controller_acceptance"))):
            return None
        attempted = moment(on.get("command_attempted_at"))
        if attempted is None or not claimed <= attempted < deadline:
            return None
        for key, expected in {"device_id":claim["device_id"], "channel":claim["channel"],
            "requested_state":"ON", "idempotency_key":identity+":ON"}.items():
            if key in on and (on[key] != expected or (key == "channel" and type(on[key]) is not int)):
                return None
        if (not _canonical(on_row)
                or _body(on_row) != {**_body(claim), "on_attempts":1, "on_outcome":on}
                or not rows.index(dispatch) < rows.index(on_row)):
            return None
        last_on = on_row
    barriers = [row for row in rows if row["action"] == "claim_auxiliary_off_attempt"]
    outcomes = [row for row in rows if row["action"] == "record_auxiliary_off_outcome"]
    if not barriers or not outcomes or rows.index(barriers[0]) <= rows.index(last_on):
        return None
    previous_time = attempted
    for number, barrier in enumerate(barriers, 1):
        at = moment(barrier.get("shutdown_attempt_claimed_at"))
        if (type(barrier.get("attempt")) is not int or barrier["attempt"] != number
                or barrier.get("shutdown_retry_contract") != "rootline_controller_shutdown.v1"
                or not _canonical(barrier) or at is None or not previous_time <= at <= now
                or set(_body(barrier)) != {"execution_id", "attempt", "shutdown_retry_contract", "shutdown_attempt_claimed_at"}):
            return None
        previous_time = at
        matches = [row for row in outcomes if row.get("attempt") == number]
        if len(matches) > 1 or (number == len(barriers) and len(matches) != 1):
            return None
        if not matches:
            continue
        outcome = matches[0]; receipt = outcome.get("outcome")
        stop_index = rows.index(barriers[number]) if number < len(barriers) else rows.index(terminal)
        if (type(outcome.get("attempt")) is not int or not _canonical(outcome)
                or _body(outcome) != {**_body(barrier), "outcome":receipt}
                or not rows.index(barrier) < rows.index(outcome) < stop_index or not isinstance(receipt, dict)):
            return None
        if number < len(barriers):
            if (receipt.get("accepted_unambiguous") is not False
                    or any(receipt.get(key) is not None for key in ("reported_confirmation","controller_acceptance","receipt_sha256"))):
                return None
            for key, expected in {"device_id":claim["device_id"], "channel":claim["channel"],
                    "requested_state":"OFF", "idempotency_key":identity+":OFF:"+str(number)}.items():
                if key in receipt and (receipt[key] != expected or (key == "channel" and type(receipt[key]) is not int)):
                    return None
            for key in ("command_attempted_at", "accepted_at"):
                if key in receipt:
                    stamp = moment(receipt[key])
                    if stamp is None or not at <= stamp <= moment(barriers[number]["shutdown_attempt_claimed_at"]):
                        return None
    if any(type(row.get("attempt")) is not int or not 1 <= row["attempt"] <= len(barriers) for row in outcomes):
        return None
    final = next(row for row in outcomes if row["attempt"] == len(barriers)); off = final["outcome"]
    stop, off_attempt = moment(off.get("accepted_at")), moment(off.get("command_attempted_at"))
    if (not command_confirmed(off, claim, "OFF") or off.get("idempotency_key") != identity+":OFF:"+str(len(barriers))
            or stop is None or off_attempt is None or not previous_time <= off_attempt <= stop <= now
            or not duty_closed(terminal) or not terminal_matches_rows(terminal, rows)):
        return None
    completed = moment(terminal.get("completed_at"))
    if completed is None or not claimed <= completed <= stop:
        return None
    expected_terminal = make_terminal(claim, off, now=completed, reason="interrupted_start_or_invalid_deadline")
    expected_terminal.update(command_program_completed=False, control_completed=False, physical_outcome="Unknown",
        fertilizer_delivery_verified=False, accounted_mixing_seconds=0, command_accounted_mixing_seconds=0)
    if (_body(terminal) != _body(expected_terminal)
            or terminal.get("event_id") != _event_id("record_auxiliary_completed", expected_terminal)):
        return None
    holds = [row for row in rows if row["action"] == "contain_auxiliary_device"]
    if len(holds) > 1:
        return None
    for hold in holds:
        expected = {**claim, "state":"claimed_recovery_required", "reason":"off_command_failed_or_unknown",
            "shutdown_verified":False, "command_duty_closed":False}
        if (any(type(hold.get(key)) is not int for key in ("channel","maximum_duration_seconds","on_attempts","off_attempts"))
                or hold.get("shutdown_verified") is not False or hold.get("command_duty_closed") is not False
                or _body(hold) != _body(expected) or hold.get("event_id") != _event_id("contain_auxiliary_device", expected)
                or not rows.index(barriers[0]) < rows.index(hold) < rows.index(barriers[-1])):
            return None
    eligibility = [row for row in rows if row["action"] == "record_auxiliary_eligibility"]
    if len(eligibility) > 1 or any(not _canonical(row) or rows.index(row) >= rows.index(claim) for row in eligibility):
        return None
    notifications = [row for row in rows if row["action"] == "record_notification_delivery"]
    for row in notifications:
        extra = {key: value for key, value in _body(row).items() if key not in _body(terminal)}
        permitted = {"notification_state", "transition_event_id", "notification_identity", "notification_observed_at",
            "delivery_ambiguous", "delivery_confirmed", "delivery_definitely_not_sent", "provider_message_id"}
        if (not set(extra) <= permitted or any(row.get(key) != value for key, value in _body(terminal).items())
                or row.get("transition_event_id") != terminal["event_id"] or row.get("notification_state") != "Completed"
                or row.get("notification_identity") != identity+":Completed" or rows.index(row) <= rows.index(terminal)
                or row.get("event_id") != _event_id("record_notification_delivery", {**terminal, **extra})):
            return None
    return {"terminal":terminal, "started_at":claimed, "stopped_at":stop,
        "uncertain_microseconds":_micros(stop-claimed)}


def closed_legacy_provider_session(rows, *, now):
    """Resolve a verified old controller duty without command credit/refund."""
    selected = _canonical_closed_chain(rows)
    if selected is None:
        return None
    claim = selected[_CLAIM]
    active = selected["mark_auxiliary_active"]
    terminal = selected["record_auxiliary_completed"]
    duration = claim.get("maximum_duration_seconds")
    claimed = moment(claim.get("claimed_at"))
    deadline = moment(claim.get("primary_stop_deadline"))
    from modules.telemetry.rootline_irrigation_lifecycle import controller_readback_time
    start = controller_readback_time(terminal, "start_evidence", "ON")
    stop = controller_readback_time(terminal, "shutdown_evidence", "OFF")
    if (claim.get("acceptance_mode") is not None or claim.get("mixer_session") is not None
            or claim.get("auxiliary_device_id") != DEVICE or claim.get("device_type") != "fertilizer_mixer"
            or claim.get("device_id") != "100204d497" or type(claim.get("channel")) is not int
            or claim["channel"] != 2 or claim.get("state") != "claimed" or claim.get("on_attempts") != 0
            or type(duration) is not int or not 0 < duration <= 1800
            or claimed is None or deadline != claimed+timedelta(seconds=duration)
            or start is None or stop is None or not claimed <= start < deadline <= stop <= now
            or terminal.get("state") != "Completed" or terminal.get("shutdown_verified") is not True
            or terminal.get("control_completed") is not True
            or terminal.get("control_completion_proof") != "authoritative_provider_on_then_off"
            or terminal.get("accounted_mixing_seconds") != duration
            or active.get("state") != "Active" or active.get("on_attempts") != 1
            or terminal.get("on_attempts") != 1
            or active.get("start_evidence") != terminal.get("start_evidence")):
        return None
    for action in (_CLAIM, "claim_auxiliary_dispatch", "record_auxiliary_on_outcome",
                   "mark_auxiliary_active", "record_auxiliary_completed"):
        if any(selected[action].get(key) != claim.get(key) for key in _IMMUTABLE):
            return None
    on = selected["record_auxiliary_on_outcome"].get("on_outcome")
    off = selected["record_auxiliary_off_outcome"].get("outcome")
    if (not isinstance(on, dict) or not isinstance(off, dict)
            or on.get("accepted_unambiguous") is not True or off.get("accepted_unambiguous") is not True
            or on.get("event") != "controller_1_ch2_on" or off.get("event") != "controller_1_ch2_off"
            or selected["record_auxiliary_on_outcome"].get("on_attempts") != 1
            or selected["claim_auxiliary_off_attempt"].get("attempt") != 1
            or selected["record_auxiliary_off_outcome"].get("attempt") != 1
            or [rows.index(selected[action]) for action in _REQUIRED] !=
                sorted(rows.index(selected[action]) for action in _REQUIRED)):
        return None
    for row in rows:
        if (row.get("execution_id") != claim["execution_id"]
                or row.get("manual_isolation_active") is True or row.get("manual_off_active") is True
                or row.get("action") in {"contain_auxiliary_device", "record_auxiliary_exception",
                    "record_auxiliary_control_pulse_stopped", "record_auxiliary_startup_aborted",
                    "record_execution_not_dispatched"}
                or row.get("command_on_receipt") is not None or row.get("command_off_receipt") is not None
                or (row.get("start_evidence") is not None and row["start_evidence"] != terminal["start_evidence"])
                or (row.get("shutdown_evidence") is not None and row["shutdown_evidence"] != terminal["shutdown_evidence"])):
            return None
    return {"terminal": terminal, "started_at": start, "stopped_at": stop}


def _candidate(*, day, now, reserved, sessions, roots, predecessor, minimum_seconds=None):
    if sessions >= SESSION_CAP:
        return None
    if minimum_seconds is None:
        from modules.telemetry.rootline_cycle_budget import ON_START_WINDOW_SECONDS
        minimum_seconds = int(ON_START_WINDOW_SECONDS) + 1
    # Future starts must outlast the existing30-second managed dispatch window.
    # Smaller residual stays recorded, never credited or refunded. Historical
    # session verification explicitly retains the former1-second admission.
    root = next((root for root in roots if root["remaining_microseconds"] >= minimum_seconds * SECOND), None)
    remaining = root["remaining_microseconds"] if root else max(0, DAY_CAP-reserved)
    # Slot identity must not vary as the clock approaches midnight. Callers
    # shorten the requested runtime; the locked claim checks its actual day.
    maximum = min(600, remaining // SECOND)
    if maximum < minimum_seconds:
        return None
    prior = ({"predecessor_execution_id": predecessor["execution_id"],
        "predecessor_terminal_event_id": predecessor["event_id"],
        "predecessor_terminal_sha256": digest(predecessor)} if predecessor else
        {"predecessor_execution_id": None, "predecessor_terminal_event_id": None,
         "predecessor_terminal_sha256": None})
    identity = {"operating_date": day, "auxiliary_device_id": DEVICE, **prior}
    return {"contract_version": CONTRACT, **identity, "session_number": sessions+1,
        "kind": "continuation" if root else "reservation",
        "reservation_id": root["reservation_id"] if root else "ROOTLINE-MIX-RESERVATION-"+digest(identity)[:24].upper(),
        "root_execution_id": root["claim"]["execution_id"] if root else None,
        "root_claim_sha256": digest(root["claim"]) if root else None,
        "remaining_microseconds": remaining, "maximum_duration_seconds": maximum}


def session_key(session):
    return "ROOTLINE-AUX-CONSUME-"+digest(session)[:24].upper()


def initial_session(now):
    day = now.astimezone(ZoneInfo("Africa/Johannesburg")).date().isoformat()
    return _candidate(day=day, now=now, reserved=0, sessions=0, roots=[], predecessor=None)


def session_for_context(context, *, now):
    if "mixer_session" in context:
        return context["mixer_session"]
    # Older callers can propose only an empty-day first slot. The locked store
    # still derives its own complete history; this is never admission authority.
    if context.get("reserved_mixing_seconds_today", 0) == 0 and context.get("verified_mixing_sessions_today", 0) == 0:
        return initial_session(now)
    return None


def session_shape(session, *, now, duration):
    return (isinstance(session, dict) and session.get("contract_version") == CONTRACT
        and session.get("operating_date") == now.astimezone(ZoneInfo("Africa/Johannesburg")).date().isoformat()
        and session.get("auxiliary_device_id") == DEVICE
        and session.get("kind") in {"reservation", "continuation"}
        and type(session.get("session_number")) is int and 1 <= session["session_number"] <= SESSION_CAP
        and type(session.get("remaining_microseconds")) is int and 0 < session["remaining_microseconds"] <= DAY_CAP
        and type(session.get("maximum_duration_seconds")) is int
        and type(duration) is int and 1 <= duration <= session["maximum_duration_seconds"] <= 600
        and duration * SECOND <= session["remaining_microseconds"])


def project_mixer_sessions(executions, *, now):
    """Derive same-day envelopes, children and the next single-use proposal.

    Unknown or malformed execution chains preserve their reserved allowance and
    grant no continuation. Children share their root allowance and each count
    toward the existing six-session limit. Plan and batch are provenance only.
    """
    from modules.telemetry.rootline_irrigation_execution_store import (
        _verified_not_dispatched, _verified_auxiliary_startup_abort, _verified_unstarted_auxiliary_reconciliation)
    now = now.astimezone(timezone.utc)
    day_start = now.astimezone(ZoneInfo("Africa/Johannesburg")).replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    day = day_start.date().isoformat()
    rows = [row for row in executions or [] if isinstance(row, dict)]
    mixer_ids = {row.get("execution_id") for row in rows if row.get("auxiliary_device_id") == DEVICE
        or row.get("device_type") == "fertilizer_mixer"
        or (row.get("device_id") == "100204d497" and row.get("channel") == 2)}
    groups = {identity: [] for identity in mixer_ids}
    for row in rows:
        if row.get("execution_id") in groups:
            groups[row.get("execution_id")].append(row)
    claims = []
    valid = True
    for identity, history in groups.items():
        if any(_verified_not_dispatched(row, history) for row in history):
            continue
        found = [row for row in history if row.get("action") == _CLAIM]
        if not found and all(row.get("action") == "record_auxiliary_eligibility" for row in history):
            continue
        if len(found) != 1 or not identity:
            valid = False
            continue
        claim = found[0]
        at = moment(claim.get("claimed_at")); duration = claim.get("maximum_duration_seconds")
        if at is None or type(duration) is not int or not 0 < duration <= 1800:
            valid = False
            continue
        if at > now:
            valid = False
        claims.append((at, str(identity), claim, history))
    claims.sort(key=lambda item: (item[0], item[1]))
    reserved = sessions = commanded = 0
    roots = []
    predecessor = None
    child_ids = []
    for at, identity, claim, history in claims:
        duration = claim["maximum_duration_seconds"]
        overlap = max(0, _micros(min(at+timedelta(seconds=duration), day_end)-max(at, day_start)))
        session = claim.get("mixer_session")
        closed = closed_command_session(history, now=now)
        no_send = closed_no_send_command_session(history, now=now) if closed is None else None
        legacy = (closed_recovered_command_session(history, now=now)
            or closed_legacy_provider_session(history, now=now)
            or closed_interrupted_command_session(history, now=now)) if closed is None else None
        unknown = closed_unknown_interrupted_session(history, now=now) if closed is None and no_send is None and legacy is None else None
        unknown_overlap = (max(0, _micros(min(unknown["stopped_at"], day_end)-max(unknown["started_at"], day_start)))
            if unknown else 0)
        legacy_overlap = (max(0, _micros(min(legacy["stopped_at"], day_end)-max(legacy["started_at"], day_start)))
            if legacy else 0)
        actual_overlap = (max(0, _micros(min(closed["stopped_at"], day_end)-max(closed["started_at"], day_start)))
            if closed else 0)
        relevant = overlap > 0 or actual_overlap > 0 or legacy_overlap > 0 or unknown_overlap > 0 or (isinstance(session, dict) and session.get("operating_date") == day)
        abort = next((row for row in history if row.get("action") == "record_auxiliary_startup_aborted"
            and _verified_auxiliary_startup_abort(row, history)), None)
        if abort is None:
            abort = next((row for row in history if row.get("action") == "reconcile_unstarted_auxiliary"
                and _verified_unstarted_auxiliary_reconciliation(row, history)), None)
        if closed is None and abort is None and legacy is None and no_send is None and unknown is None:
            valid = False
        if any(row.get("manual_isolation_active") is True or row.get("manual_off_active") is True for row in history):
            valid = False
        if not relevant:
            continue
        if at < day_start:
            # A prior day's accepted OFF can arrive after midnight. Charge its
            # current-day interval as well as any legacy reservation overlap;
            # never transfer its unused allowance into today's new envelopes.
            if session is not None and not session_shape(session, now=at, duration=duration):
                valid = False
            reserved += max(overlap, actual_overlap, legacy_overlap, unknown_overlap)
            commanded += actual_overlap
            sessions += 1
            predecessor = closed["terminal"] if closed else no_send["terminal"] if no_send else legacy["terminal"] if legacy else unknown["terminal"] if unknown else abort
            continue
        previous_stop = moment((predecessor or {}).get("command_off_receipt", {}).get("accepted_at"))
        if previous_stop is not None and at < previous_stop:
            valid = False
        root = None
        if session is not None:
            expected = _candidate(day=day, now=at, reserved=reserved, sessions=sessions,
                roots=roots, predecessor=predecessor, minimum_seconds=1)
            current_expected = _candidate(day=day, now=at, reserved=reserved, sessions=sessions,
                roots=roots, predecessor=predecessor)
            if (not session_shape(session, now=at, duration=duration) or session not in (expected, current_expected)
                    or at < day_start or at+timedelta(seconds=duration) > day_end
                    or not _canonical(claim)):
                valid = False
            elif session["kind"] == "continuation":
                root = next((root for root in roots if root["claim"]["execution_id"] == session["root_execution_id"]), None)
                if root:
                    child_ids.append(identity)
        sessions += 1
        if root is None:
            reserved += overlap
            root = {"claim": claim, "reservation_id": (session["reservation_id"]
                if isinstance(session, dict) and session.get("kind") == "reservation" else claim.get("event_id")),
                "remaining_microseconds": 0, "charged_microseconds": overlap,
                "consumed_microseconds": 0, "uncertain_microseconds": 0, "envelope_microseconds": duration*SECOND}
            roots.append(root)
        if closed:
            elapsed = closed["elapsed_microseconds"]
            root["consumed_microseconds"] += elapsed
            # An observed overrun cannot buy another allowance. Its excess is
            # charged, even though the original reservation stays immutable.
            reserved += max(0, root["consumed_microseconds"]+root["uncertain_microseconds"]-root["charged_microseconds"])
            root["charged_microseconds"] = max(root["charged_microseconds"], root["consumed_microseconds"]+root["uncertain_microseconds"])
            root["remaining_microseconds"] = (max(0, root["envelope_microseconds"]-root["consumed_microseconds"])
                if root["uncertain_microseconds"] == 0 and day_start <= at and at+timedelta(seconds=duration) <= day_end
                and day_start <= closed["stopped_at"] < day_end else 0)
            commanded += actual_overlap
            predecessor = closed["terminal"]
        elif unknown:
            # This is possible exposure, never accepted-command credit. A child
            # shares its parent's charge: debit excess against accepted root use
            # plus conservative exposure, not against the child's requested time.
            root["uncertain_microseconds"] += unknown_overlap
            used = root["consumed_microseconds"] + root["uncertain_microseconds"]
            reserved += max(0, used-root["charged_microseconds"])
            root["charged_microseconds"] = max(root["charged_microseconds"], used)
            root["remaining_microseconds"] = 0
            predecessor = unknown["terminal"]
        elif no_send:
            # Keep the same envelope and consumed ON identity. Only a fresh
            # continuation child may use the proven unconsumed remainder.
            root["remaining_microseconds"] = (max(0, root["envelope_microseconds"]-root["consumed_microseconds"])
                if root["uncertain_microseconds"] == 0 and day_start <= at and at+timedelta(seconds=duration) <= day_end
                and day_start <= no_send["stopped_at"] < day_end else 0)
            predecessor = no_send["terminal"]
        else:
            # Provider closure resolves the duty without converting controller
            # history into accepted-command seconds or unused allowance.
            reserved += max(0, legacy_overlap-overlap)
            root["remaining_microseconds"] = 0
            predecessor = legacy["terminal"] if legacy else abort
    proposal = (_candidate(day=day, now=now, reserved=reserved, sessions=sessions,
        roots=roots, predecessor=predecessor) if valid and reserved <= DAY_CAP else None)
    return {"session_history_valid": valid, "mixer_session": proposal,
        "session_reserved_microseconds": reserved, "session_count": sessions,
        "child_execution_ids": child_ids, "command_accounted_microseconds": commanded,
        "known_residual_microseconds": sum(root["remaining_microseconds"] for root in roots),
        "command_shortfall_microseconds": max(0, DAY_CAP-commanded), "physical_outcome": "Unknown"}
