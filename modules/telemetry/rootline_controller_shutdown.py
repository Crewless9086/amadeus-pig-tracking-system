"""Owned controller OFF retries on the existing execution audit rail."""
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from threading import Event
from datetime import timedelta

from modules.telemetry.rootline_command_acceptance import command_execution, command_confirmed, duty_closed


@dataclass(frozen=True)
class _OwnedShutdown:
    execution_json: str
    attempt: int
    closed: Event = field(default_factory=Event, repr=False, compare=False)


_owned_shutdown = ContextVar("rootline_owned_shutdown", default=None)


def current_owned_shutdown():
    """Only the currently locked canonical OFF dispatch can populate this slot."""
    authority = _owned_shutdown.get()
    return authority if isinstance(authority, _OwnedShutdown) and not authority.closed.is_set() else None


def dispatch_owned_off(body):
    from modules.telemetry import rootline_irrigation_execution_store as s
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    execution = body.get("execution") or {}
    dispatch = body.get("dispatch")
    if not command_execution(execution) or not callable(dispatch):
        return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_binding_invalid"}
    family = ("borehole_" if execution["device_id"] == "1002851416" else
        "auxiliary_" if execution.get("auxiliary_device_id") else "")
    claim_action, outcome_action = f"claim_{family}off_attempt", f"record_{family}off_outcome"
    unchanged = ("device_id", "channel", "claimed_at", "primary_stop_deadline", "job_id", "job_sha256", "zone_id", "auxiliary_device_id")
    def inspect(cursor):
        rows = s._managed_edge_rows(cursor, execution["execution_id"])
        originals = [row for row in rows if row.get("action") in {
            "claim_before_on", "claim_auxiliary_before_on", "claim_borehole_before_on", "adopt_borehole_observed_on", "mark_borehole_active"}]
        valid = any(all(row.get(key) == execution.get(key) for key in unchanged) for row in originals)
        valid = valid and not any(duty_closed(row) or row.get("manual_isolation_active") is True
            or row.get("action") in {
                "record_execution_not_dispatched", "record_auxiliary_startup_aborted", "record_borehole_aborted"} for row in rows)
        cursor.execute("""select exists(select 1 from public.sam_live_stock_conversation_review_events
            where event_source=%s and review_json->'rootline_execution'->>'device_id'=%s
            and review_json->'rootline_execution'->>'channel'=%s
            and review_json->'rootline_execution'->>'execution_id'<>%s
            and review_json->'rootline_execution'->>'action' in
                ('claim_before_on','claim_auxiliary_before_on','claim_borehole_before_on','adopt_borehole_observed_on')
            and (review_json->'rootline_execution'->>'claimed_at')::timestamptz>%s::timestamptz)""",
            (s.EVENT_SOURCE, execution["device_id"], str(execution["channel"]),
                execution["execution_id"], execution["claimed_at"]))
        valid = valid and not cursor.fetchone()[0]
        receipt = next((row.get("outcome") for row in rows if row.get("action") == outcome_action
            and command_confirmed(row.get("outcome"), execution, "OFF")), None)
        startup = False
        if execution["device_id"] == "1002851416" and type(execution.get("channel")) is int and execution["channel"] == 1:
            claims = [row for row in rows if row.get("action") == "claim_borehole_before_on"]
            from modules.telemetry.rootline_command_acceptance import active_command, moment
            maturities = [row for row in rows if row.get("action") in {"mark_borehole_active", "adopt_borehole_observed_on"}]
            def canonical_maturity(row):
                at = moment((row.get("command_on_receipt") or {}).get("accepted_at") or row.get("claimed_at"))
                if (row.get("execution_id") != execution.get("execution_id")
                        or row.get("device_id") != "1002851416" or type(row.get("channel")) is not int or row["channel"] != 1
                        or row.get("event_id") != s._event_id(row["action"], {k:v for k,v in row.items() if k not in {"action", "event_id"}})
                        or at is None or not active_command(row, now=at)
                        or not all(execution.get(key) == row.get(key) for key in unchanged + (
                            "execution_id", "device_key", "acceptance_mode", "contract_version", "stop_mode",
                            "execution_origin", "command_on_receipt", "command_adoption_evidence", "original_start_at",
                            "provider_start_evidence", "eligibility_sha256", "consumption_key"))):
                    return False
                if row.get("device_key") != "ewelink:ewelink_owner_account:1002851416:1":
                    return False
                if not claims:
                    # Canonical legacy Active/adopted safety OFF has no missing
                    # historical eligibility manufactured on its behalf.
                    return True
                if row.get("execution_origin") == "ha_reported_external_on":
                    return False
                return (len(claims) == 1 and s._valid_borehole_eligibility(claims[0])
                    and claims[0].get("event_id") == s._event_id("claim_borehole_before_on", claims[0])
                    and s._managed_claim_matches(rows, row, s._managed_family(borehole=True))
                    and any(item.get("action") == "claim_borehole_dispatch"
                        and item.get("event_id") == s._event_id("claim_borehole_dispatch", item)
                        and s._managed_claim_matches(rows, item, s._managed_family(borehole=True)) for item in rows)
                    and any(item.get("action") == "record_borehole_on_outcome"
                        and item.get("on_outcome") == row.get("command_on_receipt") for item in rows))
            mature = len(maturities) == 1 and canonical_maturity(maturities[0])
            if maturities and not mature:
                valid = False
            if not maturities:
                canonical = (len(claims) == 1
                    and claims[0].get("event_id") == s._event_id("claim_borehole_before_on", claims[0])
                    and s._valid_borehole_eligibility(claims[0])
                    and s._managed_claim_matches(rows, execution, s._managed_family(borehole=True))
                    and command_execution(claims[0]) and claims[0].get("operation") == "command_on"
                    and not any(row.get("action") in {"record_borehole_completed", "record_borehole_aborted",
                        "record_execution_not_dispatched"} for row in rows))
                valid = valid and canonical
                startup = canonical
        return rows, valid, receipt, startup
    def connect():
        return connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"), read_only=False, read_committed=True)
    def lock(cursor):
        cursor.execute("select pg_advisory_xact_lock(%s)", (1874320911,))
        cursor.execute("select pg_advisory_xact_lock(%s)", (1874320912,))
    with connect() as connection, connection.cursor() as cursor:
        lock(cursor)
        rows, valid, receipt, startup = inspect(cursor)
        if receipt is not None:
            return {"reused_outcome": receipt}
        if not valid:
            return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_ownership_retired"}
        attempts = [row for row in rows if row.get("action") == claim_action]
        if startup and (any(type(row.get("attempt")) is not int or row["attempt"] < 1 for row in attempts)
                or len({row["attempt"] for row in attempts}) != len(attempts)):
            return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_startup_budget_unproven"}
        if startup and (len(attempts) >= 3 or any(row["attempt"] >= 3 for row in attempts)):
            return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_startup_observation_required"}
        number = max((int(row.get("attempt") or 0) for row in attempts), default=0)+1
        cursor.execute("select clock_timestamp()")
        now = cursor.fetchone()[0]
        if attempts:
            cursor.execute("""select max(created_at) from public.sam_live_stock_conversation_review_events
                where event_source=%s and review_json->'rootline_execution'->>'execution_id'=%s
                and review_json->'rootline_execution'->>'action'=%s""",
                (s.EVENT_SOURCE, execution["execution_id"], claim_action))
            last = cursor.fetchone()[0]
            pending = any(not any(row.get("action") == outcome_action and row.get("attempt") == attempt.get("attempt")
                for row in rows) for attempt in attempts)
            if (number > 3 or pending) and (last is None or now < last+timedelta(minutes=5)):
                return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_retry_not_due"}
        slot = {"execution_id": execution["execution_id"], "attempt": number,
            "shutdown_retry_contract": "rootline_controller_shutdown.v1", "shutdown_attempt_claimed_at": now.isoformat()}
        for key in ("stop_reason", "stop_trigger"):
            original = next((row[key] for row in rows if row.get(key) is not None), execution.get(key))
            if original is not None:
                slot[key] = original
        saved = s._insert_managed_event(cursor, claim_action, slot)
        if saved.get("created") is not True:
            return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_attempt_owned"}
    # Claim committed before I/O. The second lock serializes accepted receipt reuse.
    with connect() as connection, connection.cursor() as cursor:
        lock(cursor)
        rows, valid, receipt, startup = inspect(cursor)
        if receipt is not None:
            return {"reused_outcome": receipt}
        if startup:
            attempts = [row for row in rows if row.get("action") == claim_action]
            if (number > 3 or len(attempts) > 3
                    or any(type(row.get("attempt")) is not int or not 1 <= row["attempt"] <= 3 for row in attempts)
                    or len({row["attempt"] for row in attempts}) != len(attempts)
                    or sum(row.get("attempt") == number for row in attempts) != 1):
                return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_startup_observation_required"}
        if any(row.get("action") == claim_action and int(row.get("attempt") or 0) > number for row in rows):
            return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_attempt_superseded"}
        if not valid:
            return {"accepted_unambiguous": False, "provider_command_attempted": False, "status": "shutdown_ownership_retired"}
        # Carry the exact durable ON audit only within this still-locked OFF slot.
        # Missing/unknown ON is valid recovery and keeps the original registry route.
        on = next((row.get("on_outcome") for row in rows if row.get("action") in {
            "record_on_outcome", "record_auxiliary_on_outcome", "record_borehole_on_outcome"}
            and row.get("on_outcome") == execution.get("command_on_receipt")), None)
        authority = _OwnedShutdown(json.dumps(
            {**execution, "command_on_receipt": on}, sort_keys=True, default=str), number)
        token = _owned_shutdown.set(authority)
        try:
            outcome = dispatch(number)
        except Exception:
            outcome = {"accepted_unambiguous": False, "provider_command_attempted": True, "status": "shutdown_response_unknown"}
        finally:
            authority.closed.set()
            _owned_shutdown.reset(token)
        if not isinstance(outcome, dict):
            outcome = {"accepted_unambiguous": False, "provider_command_attempted": True, "status": "shutdown_response_unknown"}
        s._insert_managed_event(cursor, outcome_action, {**slot, "outcome": outcome})
        return outcome


def bounded_off(execution, store, transport):
    outcomes, commands = [], 0
    precommand_retry_used = False
    for _ in range(3):
        outcome = store("dispatch_controller_off", {"execution": execution,
            "dispatch": lambda attempt: transport.set_state(device_id=execution["device_id"], channel=execution["channel"],
                state="OFF", idempotency_key=f"{execution['execution_id']}:OFF:{attempt}")})
        if not isinstance(outcome, dict):
            break
        if isinstance(outcome.get("reused_outcome"), dict):
            outcomes.append(outcome["reused_outcome"])
            break
        outcomes.append(outcome)
        commands += int(outcome.get("provider_command_attempted") is True)
        if command_confirmed(outcome, execution, "OFF"):
            break
        if outcome.get("provider_command_attempted") is not True:
            diagnostic = outcome.get("diagnostic") or {}
            retry = (not precommand_retry_used
                and outcome.get("provider") == "home_assistant"
                and outcome.get("accepted_unambiguous") is False
                and outcome.get("provider_command_attempted") is False
                and outcome.get("status") == "home_assistant_command_not_sent"
                and isinstance(diagnostic, dict) and diagnostic.get("category") == "timeout"
                and diagnostic.get("phase") in {"connection", "device_registry", "entity_registry"})
            if not retry:
                break
            precommand_retry_used = True
    return {"commands": commands, "outcomes": outcomes}
