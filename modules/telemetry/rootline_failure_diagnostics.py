"""Finite diagnostic metadata only: never exception messages or provider payloads."""
from collections.abc import Mapping
import re
import hashlib

_ERROR_TYPES = frozenset({
    "RuntimeError", "ValueError", "TypeError", "KeyError", "AttributeError",
    "TimeoutError", "ConnectionError", "OSError", "OperationalError",
    "InterfaceError", "DatabaseError", "ProgrammingError", "IntegrityError",
    "InternalError", "DataError", "QueryCanceled", "LockNotAvailable",
    "DeadlockDetected", "SerializationFailure", "ConnectionTimeout",
    "UndefinedTable", "UndefinedColumn", "InsufficientPrivilege",
    "InvalidTextRepresentation", "InFailedSqlTransaction", "UniqueViolation",
    "CheckViolation", "NotNullViolation", "ForeignKeyViolation",
    "TooManyConnections", "AdminShutdown", "ConnectionFailure",
    "OAuthFailure", "RequestBudgetUnavailable", "OptionalObservationDeferred",
    "RootlineExecutionStoreUnavailable", "RootlineCycleDeadlineExceeded",
    "RootlineConnectionDeadlineExceeded", "RootlineReadGroupDeadlineExceeded", "UnknownError"})
# Exact codes from the existing budget/OAuth boundaries; never accept arbitrary text.
# Exact codes from the existing budget/OAuth boundaries; never accept arbitrary text.
_REASONS = frozenset({
    'ewelink_account_binding_changed',
    'ewelink_account_identity_incomplete',
    'ewelink_account_identity_mismatch',
    'ewelink_active_duty_already_reserved',
    'ewelink_active_duty_availability_hold',
    'ewelink_active_duty_binding_invalid',
    'ewelink_active_duty_capacity_unavailable',
    'ewelink_active_duty_exhausted_or_mismatched',
    'ewelink_active_recovery_capacity_deferred',
    'ewelink_active_snapshot_capacity_owned',
    'ewelink_audit_client_unavailable',
    'ewelink_audit_commit_unproven',
    'ewelink_audit_transaction_state_unproven',
    'ewelink_budget_scope_limit',
    'ewelink_budget_scope_unavailable',
    'ewelink_cleanup_isolation_unproven',
    'ewelink_cleanup_pair_reuse_rejected',
    'ewelink_device_account_mismatch',
    'ewelink_device_status_conflict',
    'ewelink_device_status_incomplete',
    'ewelink_dispatch_busy',
    'ewelink_dispatch_clock_reversed',
    'ewelink_dispatch_deadline_reached',
    'ewelink_duty_shutdown_binding_unproven',
    'ewelink_expected_owned_device_not_found',
    'ewelink_final_on_capacity_unavailable',
    'ewelink_final_on_deadline_invalid',
    'ewelink_final_on_deadline_reached',
    'ewelink_local_five_minute_capacity_exhausted',
    'ewelink_local_rolling_capacity_exhausted',
    'ewelink_nested_audit_worker_rejected',
    'ewelink_nested_pair_rejected',
    'ewelink_nested_snapshot_rejected',
    'ewelink_no_send_outputs_not_off',
    'ewelink_no_send_status_not_fresh',
    'ewelink_optional_execution_binding_unproven',
    'ewelink_optional_observation_deferred',
    'ewelink_optional_shutdown_tail_protected',
    'ewelink_optional_snapshot_capacity_unavailable',
    'ewelink_optional_snapshot_group_exhausted',
    'ewelink_pair_admission_unproven',
    'ewelink_pair_binding_rejected',
    'ewelink_pair_capability_missing',
    'ewelink_pair_consumed',
    'ewelink_pair_context_rejected',
    'ewelink_pair_endpoint_rejected',
    'ewelink_pair_facade_rejected',
    'ewelink_pair_fence_unproven',
    'ewelink_pair_incomplete',
    'ewelink_pair_isolation_unproven',
    'ewelink_pair_nested_fence_rejected',
    'ewelink_prepared_client_identity_unproven',
    'ewelink_prepared_clients_not_distinct',
    'ewelink_prepared_clients_unavailable',
    'ewelink_prepared_fence_owner_unproven',
    'ewelink_prepared_metadata_conflict',
    'ewelink_prepared_token_changed',
    'ewelink_prepared_token_expires_before_read',
    'ewelink_prior_attempt_unresolved',
    'ewelink_probe_completion_late',
    'ewelink_provider_application_call_limit',
    'ewelink_provider_application_call_limit_hold',
    'ewelink_provider_auth_mode_rejected',
    'ewelink_provider_authentication_or_permission',
    'ewelink_provider_authentication_or_permission_hold',
    'ewelink_provider_host_rejected',
    'ewelink_provider_operation_rejected',
    'ewelink_provider_provider_response_error',
    'ewelink_provider_provider_response_error_hold',
    'ewelink_provider_provider_server_error',
    'ewelink_provider_provider_server_error_hold',
    'ewelink_provider_rate_limit',
    'ewelink_provider_rate_limit_hold',
    'ewelink_provider_redirect_rejected',
    'ewelink_provider_request_failed',
    'ewelink_provider_snapshot_binding_or_normalization_error',
    'ewelink_provider_snapshot_binding_or_normalization_error_hold',
    'ewelink_provider_transport_or_response_error',
    'ewelink_provider_transport_or_response_error_hold',
    'ewelink_read_deadline_reached',
    'ewelink_readback_device_mismatch',
    'ewelink_readback_device_class_mismatch',
    'ewelink_readback_disabled',
    'ewelink_readback_token_unavailable',
    'ewelink_refresh_recovery_required',
    'ewelink_refresh_response_incomplete',
    'ewelink_refresh_token_unavailable',
    'ewelink_registered_device_rejected',
    'ewelink_request_accounting_unavailable',
    'ewelink_request_accounting_unproven',
    'ewelink_request_ledger_invalid',
    'ewelink_request_workers_busy',
    'ewelink_snapshot_scope_changed',
    'ewelink_token_ciphertext_invalid',
    'ewelink_token_decryption_failed',
    'ewelink_unresolved_duty_limit',
    'irrigation_control_result_missing',
    'oauth_callback_malformed',
    'oauth_nonce_binding_mismatch',
    'oauth_onboarding_not_ready',
    'oauth_redirect_binding_mismatch',
    'oauth_state_expired',
    'oauth_state_invalid',
    'oauth_state_replayed_or_expired',
    'oauth_token_expiry_incomplete',
    'oauth_token_response_incomplete',
})
_ACTIONS = frozenset({"load_current_water_energy_evidence", "load_canonical_irrigation_history",
    "append_water_energy_plan", "get_current_water_energy_plan",
    "load_active", "load_job_events", "load_zone_containment", "load_eligibility",
    "load_active_auxiliaries", "load_active_borehole", "load_eskom_events", "record_eligibility", "claim_before_on"})
_RECORDER_STATUSES = frozenset({"database_url_not_configured", "psycopg_dependency_missing",
    "sam_live_stock_review_event_write_failed"})


_INPUT_SOURCES = frozenset({'irrigation_history', 'power', 'weather', 'forecast',
    'history', 'tanks', 'balances', 'unattributed'})


def sanitize_input_failures(value):
    """Source labels and registered exception classes, never packet text."""
    if not isinstance(value, list):
        return []
    result = []
    for row in value[:8]:
        if not isinstance(row, Mapping):
            continue
        source, cause = row.get('source'), row.get('cause_type')
        if not isinstance(source, str) or source not in _INPUT_SOURCES:
            continue
        clean = {'source': source, 'cause_type': cause if isinstance(cause, str)
            and cause in _ERROR_TYPES else 'UnknownError'}
        if clean not in result:
            result.append(clean)
    return result


_CANCELLATION_PRIMARY_MESSAGES = {
    "canceling statement due to statement timeout": "statement_timeout",
    "canceling statement due to user request": "user_request",
}
_CANCELLATION_MECHANISMS = frozenset({"statement_timeout", "user_request", "unknown"})


def sql_failure_attribution(statement, exc):
    """Failure-only SQL identity and exact server classification; never parameters/text.

    Unsupported SQL objects are unattributed, never rendered with str/as_string.
    user_request labels the server message, not the identity of a cancelling actor.
    """
    result = {}
    if type(statement) is str:
        try:
            result["statement_sha256"] = hashlib.sha256(statement.encode("utf-8")).hexdigest()
        except Exception:
            pass  # Unencodable SQL must not replace the original failure.
    try:
        sqlstate = getattr(exc, "sqlstate", None)
        if type(sqlstate) is str and sqlstate == "57014":
            primary = getattr(getattr(exc, "diag", None), "message_primary", None)
            result["cancellation_mechanism"] = (_CANCELLATION_PRIMARY_MESSAGES.get(primary, "unknown")
                if type(primary) is str else "unknown")
    except Exception:
        pass  # Driver diagnostic access is optional and never exposes exception text.
    return result


def sanitize_failure(value):
    """Revalidate even typed metadata at the durable boundary; drop unknown fields."""
    if not isinstance(value, Mapping):
        return {}
    result = {}
    for key in ("error_type", "cause_type"):
        if key in value:
            result[key] = value[key] if isinstance(value[key], str) and value[key] in _ERROR_TYPES else "UnknownError"
    for key, allowed in (("reason", _REASONS), ("store_action", _ACTIONS),
            ("plan_status", {'daily_program_append_failed', 'water_energy_schema_unavailable', 'owner_identity_required', 'unsafe_or_invalid_plan', 'no_current_water_energy_plan', 'database_not_configured', 'daily_program_readback_mismatch', 'water_energy_plan_append_failed'}),
            ("read_stage", {"connection_setup", "candidate", "idle", "full_fallback"}),
            ("accounting_stage", {"locked", "append"}),
            ("accounting_operation", {"connection_acquire", "fence_enter", "fence_setup", "fence_acquire", "fenced_body", "fence_close",
                "clock_read", "fence_clock", "ledger_load", "admission_preimage", "counts_fallback",
                "reserve_terminal_read", "audit_transaction", "audit_setup", "audit_record", "audit_readback", "audit_commit",
                "review_event_insert", "review_event_count", "review_event_receipt_read", "review_event_transaction"}), ("recorder_status", _RECORDER_STATUSES)):
        if isinstance(value.get(key), str) and value[key] in allowed:
            result[key] = value[key]
    inputs = sanitize_input_failures(value.get("input_failures"))
    if inputs:
        result["input_failures"] = inputs
    sqlstate = value.get("sqlstate")
    if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate):
        result["sqlstate"] = sqlstate
    statement_sha256 = value.get("statement_sha256")
    if type(statement_sha256) is str and re.fullmatch(r"[0-9a-f]{64}", statement_sha256):
        result["statement_sha256"] = statement_sha256
    mechanism = value.get("cancellation_mechanism")
    if type(mechanism) is str and mechanism in _CANCELLATION_MECHANISMS:
        result["cancellation_mechanism"] = mechanism
    status = value.get("recorder_http_status")
    if type(status) is int and 100 <= status <= 599:
        result["recorder_http_status"] = status
    # Finite measurements only; never SQL, URLs or exception text.
    for key in ("statement_timeout_ms", "query_elapsed_ms", "dispatch_remaining_ms",
                "group_remaining_ms", "cycle_remaining_ms"):
        measured = value.get(key)
        if type(measured) is int and 0 <= measured <= 86400000:
            result[key] = measured
    return result


def exception_failure(exc):
    result = sanitize_failure(getattr(exc, "failure_diagnostics", None))
    result.update(sanitize_failure({"error_type": type(exc).__name__,
        "store_action": getattr(exc, "action", None)}))
    # Only exact registered codes may leave an exception. No free text is copied.
    if len(exc.args) == 1 and isinstance(exc.args[0], str) and exc.args[0] in _REASONS:
        result["reason"] = exc.args[0]
    return result

_NO_SEND_STAGES = frozenset({"context", "prepared", "token_current", "device_status", "device_list",
    "proof_received", "preparation", "token_lookup", "native_clients", "token_refresh", "family",
    "preliminary_preimage", "hardware_lock", "locked_preimage", "final_read", "final_preimage",
    "terminal_insert", "terminal_commit", "preimage", "final_proof", "deferred_proof", "optional_proof", "optional_budget"})
_NO_SEND_REASONS = _REASONS | frozenset({"changed_or_consumed", "prepared_metadata_changed",
    "registered_target_rejected", "readback_disabled", "reader_or_identity_missing", "unproven",
    "changed_during_preparation", "changed_during_final_read", "conflicting_identity", "database_unavailable",
    "deadline", "read_unavailable", "unavailable", "after_bc_admission", "rootline_cycle_deadline_exceeded"})


def sanitize_no_send(value):
    """Project only finite recovery diagnostics, never provider or SQL messages."""
    if not isinstance(value, Mapping):
        return {}
    stage, reason = value.get("no_send_stage"), value.get("no_send_reason")
    if (not isinstance(stage, str) or not isinstance(reason, str)
            or stage not in _NO_SEND_STAGES or reason not in _NO_SEND_REASONS):
        return {}
    return {"no_send_stage": stage, "no_send_reason": reason,
        "error_type": "no_send_" + stage + "_" + reason}
_AUXILIARY_ADMISSION_REASONS = frozenset({
    "shared_fertilizer_pump_busy", "task_not_ready", "eligibility_unproven", "canonical_device_not_standing_active",
    "canonical_timed_authority_unproven", "auxiliary_context_incomplete", "auxiliary_device_not_registered",
    "auxiliary_authority_disabled", "fertilizer_exception_or_shutdown_unverified", "plan_generation_missing",
    "provider_read_required", "auxiliary_safety_unproven", "active_parent_command_unproven",
    "injection_policy_invalid", "injection_count_changed_during_parent", "irrigation_job_binding_incomplete",
    "exactly_one_bc_zone_required", "clean_water_preflow_incomplete", "active_zone_unverified",
    "active_irrigation_outputs_unverified", "current_day_fertilizer_history_incomplete",
    "current_batch_premix_unproven", "pulse_limit_reached", "two_pulse_limit_reached",
    "pulse_spacing_incomplete", "clean_water_flush_window_incomplete", "batch_or_owner_programme_required",
    "current_fertilizer_need_unproven", "planned_mixing_runtime_invalid", "mixing_history_incomplete",
    "daily_mixing_session_cap_reached", "mixing_session_unavailable", "mixing_session_operating_day_exceeded",
    "daily_mixing_cap_reached", "low_power_mix_deferred"})


def sanitize_auxiliary_rejections(value):
    if not isinstance(value, list):
        return []
    result = []
    for row in value[:2]:
        if not isinstance(row, Mapping) or not isinstance(row.get("device"), str) or row.get("device") not in {"FERTILIZER-INJECTION-CH1", "FERTILIZER-MIXER-CH2"}:
            continue
        reason = row.get("reason")
        clean = {"device": row["device"], "reason": reason if isinstance(reason, str) and reason in _AUXILIARY_ADMISSION_REASONS else "eligibility_unproven"}
        failure = sanitize_failure(row.get("current_failure"))
        if failure:
            clean["current_failure"] = failure
        result.append(clean)
    return result
