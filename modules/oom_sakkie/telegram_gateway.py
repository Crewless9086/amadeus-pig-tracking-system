import hmac
import logging
import os
import time
from datetime import datetime, timezone

from modules.oom_sakkie.gateway_authority import issue_gateway_owner_authority
from modules.oom_sakkie.service import TELEGRAM_OWNER_AUTHORITY, handle_message, model_budget_denial_result
from modules.oom_sakkie.model_budget import ModelBudgetError
from modules.oom_sakkie.owner_task_lifecycle import handle_owner_task_input
from modules.oom_sakkie.herdmaster_health_loss_runtime import handle_authenticated_health_loss_message
from modules.oom_sakkie.herdmaster_farrowing_runtime import handle_farrowing_litter_message
from modules.oom_sakkie.herdmaster_litter_first_treatment_runtime import handle_litter_first_treatment_message
from modules.oom_sakkie.operational_specialist_intake import (
    handle_operational_specialist_message, is_exact_fertilizer_commissioning_request,
    recover_contextual_specialist_replay, is_exact_borehole_instruction)
from modules.oom_sakkie.family_message_lifecycle import deliver_family_result, mission_identity
from modules.oom_sakkie.farm_manager_runtime import handle_farm_manager_round
from modules.oom_sakkie.owner_conversation_front_door import build_owner_clarification
from modules.oom_sakkie.owner_operational_continuation import handle_owner_operational_continuation
from modules.oom_sakkie.grouped_weight_runtime import handle_grouped_weight_message
from modules.oom_sakkie.herdmaster_breeding_exposure_runtime import handle_grouped_breeding_message
from modules.oom_sakkie.semantic_front_door import interpret_owner_message, semantic_front_door_policy
from modules.oom_sakkie.rootline_reassessment_lifecycle import reassess_rootline, record_reassessment_delivery
from modules.oom_sakkie.family_access import (
    FamilyRole, authorize_family_message, family_access_policy, resolve_family_principal,
)
from modules.oom_sakkie.telegram_voice import is_telegram_voice_payload, prepare_telegram_voice_input
from modules.oom_sakkie.family_runtime import handle_family_runtime_message
from modules.oom_sakkie.family_rootline_callback import (
    CALLBACK_PREFIX as FAMILY_CALLBACK_PREFIX, bind_family_rootline_preview_card,
    prepare_family_rootline_preview, handle_family_rootline_callback,
)
from modules.oom_sakkie.family_specialist_adapters import (
    family_replay_store, herdmaster_family_observation, load_family_question,
    load_family_summary, retain_family_question_reply, rootline_family_handoff,
)
from modules.oom_sakkie.herdmaster_auction_runtime import handle_auction_confirmation
from modules.oom_sakkie.protected_action_runtime import handle_protected_action_input
from modules.oom_sakkie.herdmaster_request_runtime import (
    delivery_retry_authority_for, handle_herdmaster_request)
from modules.oom_sakkie.beacon_request_runtime import handle_beacon_request
from modules.oom_sakkie.documents_green_request_runtime import handle_documents_green_request
from modules.oom_sakkie.manager_question_runtime import (
    handle_manager_question_reply, load_active_manager_question,
    semantic_context_with_manager_question)
from modules.beacon.media_intake import (
    IntakeStore, handle_telegram_media_intake, telegram_media_envelope)
from modules.oom_sakkie.protected_action_claims import CALLBACK_PREFIX, create_claim


TRUTHY = {"1", "true", "yes", "on"}


def _bind_protected_preview_card(result, delivery):
    token=str(result.get("callback_token") or "")
    if (delivery.get("status") == "protected_delivery_replayed_noop"
            and delivery.get("delivery_confirmed") is True):
        delivery = {**delivery, "telegram_message_id": str(delivery.get("provider_card_message_id") or "")}
    message_id=str(delivery.get("telegram_message_id") or (
        delivery.get("provider_card_message_id") if delivery.get("delivery_confirmed") is True else "") or "")
    if not token or not delivery.get("success"):
        return delivery
    if not message_id:
        return {**delivery,"success":False,"status":"protected_preview_card_identity_missing"}
    try:
        from modules.oom_sakkie.protected_action_claims import bind_claim_card
        bound=bind_claim_card(token,message_id)
    except Exception:
        bound=False
    if not bound:
        return {**delivery,"success":False,"status":"protected_preview_card_binding_unavailable",
          "do_not_retry_provider_effect":True}
    return {**delivery,"protected_preview_card_bound":True}
ENABLED_ENV = "OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED"
TOKEN_ENV = "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN"
ALLOWED_USER_IDS_ENV = "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS"
TLS_CONFIRMED_ENV = "OOM_SAKKIE_TELEGRAM_TLS_CONFIRMED"
RATE_LIMIT_MODEL_ACCEPTED_ENV = "OOM_SAKKIE_TELEGRAM_RATE_LIMIT_MODEL_ACCEPTED"
MAX_TELEGRAM_TEXT_CHARS = 2000
MIN_TOKEN_CHARS = 32
AUTH_FAILURE_LIMIT = 8
AUTH_FAILURE_WINDOW_SECONDS = 60
AUTH_LOCKOUT_SECONDS = 300
_AUTH_FAILURE_TIMES = []
_AUTH_LOCKED_UNTIL = 0.0


def _create_album_finish_claim(preview, parsed):
    """Never let an older concurrent progress snapshot supersede a newer claim."""
    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_rootline_postgres
    with connect_bounded_rootline_postgres(database_url=os.environ.get("DATABASE_URL"),
            read_only=False) as connection, connection.cursor() as cursor:
        cursor.execute("select pg_advisory_lock(hashtextextended(%s,0))",
            ("beacon-album-claim:"+preview["intake_group_id"],))
        current,status=IntakeStore().album_progress({"group_id":preview["intake_group_id"]})
        if status>=400 or current.get("canonical_digest")!=preview["canonical_digest"]:
            return None
        return create_claim(action_kind="beacon_private_album_finish",
            owner_user_id=parsed["telegram_user_id"], private_chat_id=parsed["telegram_chat_id"],
            mission_id=preview["intake_group_id"], provider_message_id=parsed["provider_message_id"],
            evidence_generation=preview["canonical_digest"], preview_payload=preview,
            ttl_minutes=1440)


def telegram_gateway_policy(environ=None):
    source = environ if environ is not None else os.environ
    semantic_policy = semantic_front_door_policy(source)
    explicitly_enabled = _env_truthy(source.get(ENABLED_ENV))
    token = str(source.get(TOKEN_ENV, "") or "").strip()
    token_configured = bool(token)
    token_meets_minimum = len(token) >= MIN_TOKEN_CHARS
    allowed_ids = _allowed_user_ids(source)
    auth_locked = _auth_locked()
    owner_task_bot_configured = bool(_owner_task_bot_token(source))
    return {
        "enabled": explicitly_enabled and token_configured and token_meets_minimum and bool(allowed_ids) and not auth_locked,
        "explicitly_enabled": explicitly_enabled,
        "configured": token_configured,
        "token_meets_minimum_entropy": token_meets_minimum,
        "minimum_token_chars": MIN_TOKEN_CHARS,
        "mode": "read_only_owner_gateway",
        "route": "POST /api/oom-sakkie/channels/telegram/message",
        "auth": "bearer_or_x_oom_sakkie_telegram_token",
        "allowed_user_ids_required": True,
        "allowed_user_ids_configured": bool(allowed_ids),
        "allowed_user_ids_count": len(allowed_ids),
        "auth_rate_limit": {
            "enabled": True,
            "failure_limit": AUTH_FAILURE_LIMIT,
            "window_seconds": AUTH_FAILURE_WINDOW_SECONDS,
            "lockout_seconds": AUTH_LOCKOUT_SECONDS,
            "locked": auth_locked,
        },
        "sends_telegram": False,
        "reply_transport": "caller_or_provider_bound_family_lifecycle",
        "owner_task_lifecycle": {
            "enabled": owner_task_bot_configured,
            "canonical_bot": "existing_sam_oom_owner_bot",
            "sends_telegram": owner_task_bot_configured,
            "reply_transport": "backend_handles_owner_task_delivery",
            "scope": "authenticated_active_owner_request_acknowledgement_result_or_systemic_exception_only",
            "requires_provider_message_identity": True,
            "ambiguous_delivery_retries": False,
        },
        "provider_bound_family_delivery": {
            "enabled": bool(str(source.get("DATABASE_URL") or "").strip()),
            "requires_authenticated_private_owner": True,
            "requires_provider_message_identity": True,
            "deduplicated": True,
            "scope": "visible_acknowledgement_or_consolidated_read_only_result",
        },
        "deterministic_only": not (semantic_policy["enabled"] and semantic_policy["configured"]),
        "semantic_front_door": semantic_policy,
        "family_access": {
            "contract_version": "oom_sakkie_family_access_v1",
            "configured": family_access_policy(source)["configuration_valid"],
            "protected_actions_owner_only": True,
        },
        "can_trigger_outbound_llm": semantic_policy["enabled"] and semantic_policy["configured"],
        "minimum_token_entropy": "Requires a long random token of at least 32 characters before the gateway can enable.",
        "direct_bot_cutover_enabled": False,
        "writes": False,
        "records_audit_trace": None,
        "audit_trace_mode": "tool_dependent",
        "writes_note": (
            "writes=false means no farm/control/public-output write. Ordinary "
            "tools append their normal audit trace; ROOTLINE intentionally "
            "returns not_stored_rootline_zero_write."
        ),
        "dispatch_enabled": False,
        "changes_runtime_now": False,
        "changes_prompt_now": False,
        "physical_controls_enabled": False,
        "customer_public_output_enabled": False,
    }


def telegram_gateway_exposure_preflight(environ=None):
    source = environ if environ is not None else os.environ
    policy = telegram_gateway_policy(environ=source)
    automated_checks = [
        _check("explicitly_enabled", policy["explicitly_enabled"], "OOM_SAKKIE_TELEGRAM_GATEWAY_ENABLED is truthy."),
        _check("token_configured", policy["configured"], "OOM_SAKKIE_TELEGRAM_GATEWAY_TOKEN is configured."),
        _check("token_minimum_length", policy["token_meets_minimum_entropy"], f"Token is at least {MIN_TOKEN_CHARS} characters."),
        _check("allowed_user_ids_configured", policy["allowed_user_ids_configured"], "OOM_SAKKIE_TELEGRAM_ALLOWED_USER_IDS is configured."),
        _check("constant_time_compare", True, "Token comparison uses hmac.compare_digest."),
        _check("auth_lockout_enabled", policy["auth_rate_limit"]["enabled"], "Repeated bad tokens trigger a fail-closed lockout."),
        _check("semantic_llm_has_zero_authority", not policy["semantic_front_door"]["can_execute"],
               "The semantic LLM interprets text only; deterministic specialist boundaries retain authority."),
        _check("ordinary_reply_transport_bounded", not policy["sends_telegram"] and not policy["direct_bot_cutover_enabled"],
               "The gateway itself has no ambient send authority; authenticated provider-bound family lifecycles may deliver through the existing owner bot."),
        _check("owner_task_send_is_scoped", not policy["owner_task_lifecycle"]["enabled"] or (
               policy["owner_task_lifecycle"]["requires_provider_message_identity"]
               and not policy["owner_task_lifecycle"]["ambiguous_delivery_retries"]),
               "When configured, owner-task sends use the existing owner bot, require provider identity, and never retry ambiguity."),
        _check("no_farm_control_write", not policy["writes"] and not policy["dispatch_enabled"], "Gateway does not write farm/control/public output or dispatch."),
        _check(
            "audit_trace_disclosed",
            policy["audit_trace_mode"] == "tool_dependent",
            "Audit storage is reported from the selected tool's trace_store result.",
        ),
    ]
    manual_checks = [
        _check("tls_termination_confirmed", _env_truthy(source.get(TLS_CONFIRMED_ENV)), "Confirm HTTPS/TLS terminates before public traffic reaches the route."),
        _check("rate_limit_model_accepted", _env_truthy(source.get(RATE_LIMIT_MODEL_ACCEPTED_ENV)), "Accept current in-process global lockout, or replace it with shared per-IP throttling before multi-worker production."),
    ]
    automated_ready = all(item["pass"] for item in automated_checks)
    public_ready = automated_ready and all(item["pass"] for item in manual_checks)
    if public_ready:
        status = "public_exposure_ready"
    elif automated_ready:
        status = "private_test_ready_manual_public_checks_pending"
    else:
        status = "blocked"
    return {
        "success": True,
        "status": status,
        "mode": "telegram_gateway_exposure_preflight_only",
        "telegram_gateway": policy,
        "private_test_ready": automated_ready,
        "public_exposure_ready": public_ready,
        "automated_checks": automated_checks,
        "manual_checks": manual_checks,
        "manual_confirm_envs": [TLS_CONFIRMED_ENV, RATE_LIMIT_MODEL_ACCEPTED_ENV],
        "rate_limit_note": "Current auth lockout is in-process and global: acceptable for the local/private trial, but not owner-immune or shared across multiple workers.",
        "sends_telegram": False,
        "direct_bot_cutover_enabled": False,
        "can_trigger_outbound_llm": False,
        "writes": False,
        "records_audit_trace": policy["records_audit_trace"],
        "audit_trace_mode": policy["audit_trace_mode"],
        "dispatch_enabled": False,
        "changes_runtime_now": False,
        "changes_prompt_now": False,
        "physical_controls_enabled": False,
        "customer_public_output_enabled": False,
    }


def _delivery_disabled_internal_proof(payload, headers):
    return (
        str((headers or {}).get("X-Oom-Sakkie-Delivery-Mode") or
            (headers or {}).get("x-oom-sakkie-delivery-mode") or "").strip().casefold()
        == "disabled-internal-proof"
        and str((payload or {}).get("internal_proof_identity") or "").startswith("BMQ-")
    )


def handle_telegram_gateway_message(payload, headers=None, environ=None):
    policy = telegram_gateway_policy(environ=environ)
    if not policy["explicitly_enabled"]:
        return _gateway_result(False, "telegram_gateway_disabled", policy, 503)
    if not policy["configured"]:
        return _gateway_result(False, "telegram_gateway_token_not_configured", policy, 503)
    if not policy["token_meets_minimum_entropy"]:
        return _gateway_result(False, "telegram_gateway_token_too_short", policy, 503)
    if not policy["allowed_user_ids_configured"]:
        return _gateway_result(False, "telegram_gateway_allowed_user_ids_required", policy, 503)
    if policy["auth_rate_limit"]["locked"]:
        return _gateway_result(False, "telegram_gateway_auth_rate_limited", policy, 429)
    if not _token_matches(headers or {}, environ=environ):
        _record_auth_failure()
        return _gateway_result(False, "telegram_gateway_auth_denied", policy, 403)

    body, status = _dispatch_authenticated_telegram_message(
        payload, environ=environ, policy=policy,
        delivery_disabled_proof=_delivery_disabled_internal_proof(payload, headers))
    body["telegram_intake"] = "authenticated_gateway_relay"
    return body, status


def _dispatch_authenticated_telegram_message(payload, *, environ, policy,
                                             delivery_disabled_proof=False,
                                             require_backend_delivery=False):
    """Shared routing after an entrypoint's credential gate; never a payload flag."""
    source = environ if environ is not None else os.environ
    try:
        parsed = parse_telegram_gateway_payload(payload)
    except TelegramPayloadError as exc:
        return _gateway_result(False, str(exc), policy, 400)
    allowed_ids = _allowed_user_ids(source)
    if allowed_ids and parsed["telegram_user_id"] not in allowed_ids:
        return _gateway_result(False, "telegram_user_not_allowed", policy, 403)
    family_principal = resolve_family_principal(parsed, source)
    if family_principal.role is FamilyRole.UNKNOWN_SENDER:
        return _gateway_result(False, "telegram_family_identity_not_authorized", policy, 403)
    parsed["output_language"] = family_principal.language
    if is_telegram_voice_payload(payload):
        parsed, voice_response = prepare_telegram_voice_input(payload, parsed, environ=source)
        if voice_response is not None:
            return voice_response
    farm_manager_principal = family_principal.role is FamilyRole.FARM_MANAGER
    if str(parsed.get("callback_data") or "").startswith(FAMILY_CALLBACK_PREFIX):
        if family_principal.role is not FamilyRole.FARM_MANAGER:
            callback_result, callback_status = ({"success": False,
                "status": "family_rootline_callback_unauthorized", "hardware_commands": 0,
                "writes_farm_data": False}, 403)
        else:
            callback_result, callback_status = handle_family_rootline_callback(parsed,
                family_principal, callback_data=parsed["callback_data"],
                rootline_adapter=rootline_family_handoff, replay_store=family_replay_store)
        delivery = ({"success": True, "telegram_sends": 0, "telegram_edits": 0}
            if callback_result.get("suppress_family_delivery") or not callback_result.get("answer")
            else deliver_family_result(parsed, callback_result, specialist="ROOTLINE"))
        acknowledgement = _acknowledge_family_callback(parsed["callback_query_id"], source)
        body, _ = _gateway_result(callback_result.get("success") is True,
            str(callback_result.get("status") or "family_rootline_callback_contained"),
            policy, callback_status)
        body.update({"message": callback_result, "delivery": delivery,
            "callback_acknowledgement": acknowledgement,
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
            "writes": False, "hardware_commands": int(callback_result.get("hardware_commands") or 0)})
        return body, callback_status if acknowledgement.get("success") else 202
    if family_principal.role not in {FamilyRole.OWNER, FamilyRole.FARM_MANAGER}:
        return _family_gateway_response(parsed, family_principal, policy)

    from modules.oom_sakkie.herdmaster_purpose_telegram import applicable as purpose_applicable, handle_purpose_message
    if purpose_applicable(parsed):
        authority = issue_gateway_owner_authority(parsed["telegram_user_id"], parsed["telegram_chat_id"],
            principal_role=family_principal.role.value, capabilities=family_principal.effective_permissions)
        acknowledgement = (_acknowledge_family_callback(parsed["callback_query_id"], source)
            if parsed.get("callback_query_id") else None)
        result, status = handle_purpose_message(parsed, authority)
        body, status = _protected_gateway_response(parsed, policy, result, status)
        if acknowledgement is not None:
            body["callback_acknowledgement"] = acknowledgement
        return body, status

    media = telegram_media_envelope(payload)
    if media is not None:
        intake, intake_status = handle_telegram_media_intake(payload, environ=source)
        receipt_text = str(intake.get("receipt_text") or "")
        claim = None
        claim_store_unavailable = False
        stored_count = int(intake.get("stored_count") or 0)
        if (intake.get("album_progress_verified") is True
                and (stored_count < 1 or len(str(intake.get("canonical_digest") or "")) != 64)):
            claim_store_unavailable = True
        if intake_status < 400 and receipt_text and stored_count:
            preview = {"contract_version": "beacon_private_album_finish_v1",
                "intake_group_id": str(intake.get("receipt_mission_id") or ""),
                "canonical_digest": str(intake.get("canonical_digest") or ""),
                "stored_count": stored_count,
                "owner_context": str(intake.get("owner_context") or ""),
                "contact_sheet_available": intake.get("contact_sheet_available") is True}
            try:
                claim = _create_album_finish_claim(preview,parsed)
            except RuntimeError:
                # A completed or superseded claim is durable authority to avoid
                # minting another action. The lifecycle below remains fail-closed.
                claim = None
            except Exception:
                claim_store_unavailable = True
                claim = None
            if intake.get("album_progress_verified") is True and claim is None:
                claim_store_unavailable = True
            receipt_text = (f"BEACON has stored {stored_count} photograph"
                f"{'s' if stored_count != 1 else ''} privately in this album. "
                "Add any remaining photographs, then tap Finish Album. "
                "Library acceptance, public-use approval, campaign review and publication are separate later actions.")
        delivery = {"success": True, "status": "media_receipt_not_required",
                    "telegram_sends": 0, "telegram_edits": 0}
        if receipt_text and not claim_store_unavailable:
            receipt_mission = str(intake.get("receipt_mission_id") or "")
            delivery = deliver_family_result(
                parsed, {"answer": receipt_text, "status": "media_album_received",
                         "owner_visible_card_policy": "album_progress_card",
                         "album_progress_serialization_required": True,
                         "album_progress_verified": intake.get("album_progress_verified") is True,
                         "album_stored_count": stored_count,
                         "album_canonical_digest": str(intake.get("canonical_digest") or ""),
                         "callback_token":str((claim or {}).get("callback_token") or ""),
                         "preview_digest":str((claim or {}).get("preview_digest") or ""),
                         "action_kind":str((claim or {}).get("action_kind") or ""),
                         "reply_markup": {"inline_keyboard": [[{"text": "Finish Album",
                             "callback_data": f"{CALLBACK_PREFIX}{claim['callback_token']}:confirm"}]]}
                             if claim else {"inline_keyboard": []},
                         "writes_farm_data": False, "hardware_commands": 0},
                specialist="BEACON_MEDIA", mission_id=receipt_mission,
                card_mission_id=receipt_mission,
                sender=lambda chat_id, text: _send_owner_task_telegram(chat_id, text, source),
            )
            if claim:
                delivery = _bind_protected_preview_card(claim, delivery)
        if claim_store_unavailable:
            delivery = {"success": False, "status": "media_album_finish_claim_unavailable",
                "telegram_sends": 0, "telegram_edits": 0}
        intake.update({"handled": True, "delivery": delivery,
                       "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
                       "reply_transport": "family_message_lifecycle"})
        return intake, intake_status if delivery.get("success") else 202

    # The owner-task lifecycle accepts arbitrary specialist identities and is
    # therefore not an Oom Sakkie farm-specialist capability surface. Keep it
    # structurally owner-only so FARM_MANAGER can never dispatch CORE, CHARLIE
    # or development tasks through an allow-list identity check.
    owner_task, owner_task_status = ({"handled": False}, 200)
    if family_principal.role is FamilyRole.OWNER and not is_exact_borehole_instruction(parsed):
        owner_task, owner_task_status = handle_owner_task_input(
            payload,
            environ=source,
            telegram_sender=lambda chat_id, text, purpose: _send_owner_task_telegram(
                chat_id, text, source),
        )
    if owner_task.get("handled"):
        owner_task.update({
            "mode": "authenticated_gateway_owner_task",
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": any(int(owner_task.get(key) or 0) > 0 for key in
                                  ("acknowledgements", "results", "systemic_exceptions")),
            "direct_bot_cutover_enabled": False,
            "can_trigger_outbound_llm": False,
            "writes": False,
            "records_audit_trace": True,
            "dispatch_enabled": False,
            "changes_runtime_now": False,
            "changes_prompt_now": False,
            "physical_controls_enabled": False,
            "customer_public_output_enabled": False,
        })
        return owner_task, owner_task_status

    if not parsed["text"]:
        return _gateway_result(False, "telegram_text_required", policy, 400)
    gateway_authority = issue_gateway_owner_authority(
        parsed["telegram_user_id"],
        parsed["telegram_chat_id"],
        principal_role=family_principal.role.value,
        capabilities=family_principal.effective_permissions,
    )
    if parsed["telegram_chat_type"] != "private":
        gateway_authority = None

    if gateway_authority is not None:
        replay_result = recover_contextual_specialist_replay(parsed)
        if replay_result and replay_result.get("handled"):
            if (str(replay_result.get("status") or "") == "specialist_accepted"
                    and str(replay_result.get("next_specialist_step") or "") ==
                        "supervised_fertilizer_mixer_proof"):
                from modules.oom_sakkie.rootline_fertilizer_commissioning_runtime import (
                    execute_fertilizer_commissioning_under_standing_authority,
                )
                replay_result = execute_fertilizer_commissioning_under_standing_authority(owner_result=replay_result,
                    parsed=parsed, gateway_authority=gateway_authority)
                delivery = deliver_family_result(parsed, replay_result,
                    specialist="ROOTLINE",
                    mission_id=str(replay_result.get("mission_id") or ""),
                    card_mission_id=str(replay_result.get("card_mission_id") or ""))
                delivery = _bind_protected_preview_card(replay_result, delivery)
                body, _ = _gateway_result(delivery.get("success") is True,
                    str(replay_result.get("status") or "contained"), policy, 200)
                body.update({"telegram_user_id": parsed["telegram_user_id"],
                    "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
                    "answer": replay_result.get("answer", ""), "message": replay_result,
                    "delivery": delivery, "records_audit_trace": True,
                    "reply_transport": "backend_handles_owner_task_delivery",
                    "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
                return body, 200 if delivery.get("success") else 202
            if replay_result.get("delivery_recovery_required") is True:
                delivery = deliver_family_result(parsed, replay_result,
                    specialist=str(replay_result.get("specialist_identity") or "OOM_SAKKIE"),
                    mission_id=str(replay_result.get("mission_id") or ""),
                    card_mission_id=str(replay_result.get("card_mission_id") or ""))
                body, _ = _gateway_result(delivery.get("success") is True,
                    str(replay_result.get("status") or "contained"), policy, 200)
                body.update({"telegram_user_id": parsed["telegram_user_id"],
                    "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
                    "answer": replay_result.get("answer", ""), "message": replay_result,
                    "delivery": delivery, "records_audit_trace": True,
                    "reply_transport": "backend_handles_owner_task_delivery",
                    "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
                return body, 200 if delivery.get("success") else 202
            body, _ = _gateway_result(True, str(replay_result.get("status") or "replay_suppressed"),
                                      policy, 200)
            body.update({"telegram_user_id": parsed["telegram_user_id"],
                "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
                "answer": replay_result.get("answer", ""), "message": replay_result,
                "delivery": {"success": True, "status": "owner_delivery_suppressed_replay_or_metadata",
                             "telegram_sends": 0, "telegram_edits": 0},
                "records_audit_trace": True,
                "reply_transport": "backend_handles_owner_task_delivery", "sends_telegram": False})
            return body, 200

    auction_result, auction_status = handle_auction_confirmation(parsed, gateway_authority)
    if auction_result.get("handled"):
        delivery = ({"success": True, "telegram_sends": 0, "telegram_edits": 0,
                     "status": "owner_delivery_suppressed_replay"}
                    if auction_result.get("suppress_owner_delivery") else
                    deliver_family_result(parsed, auction_result, specialist="HERDMASTER",
                        mission_id=str(auction_result.get("mission_id") or ""),
                        card_mission_id=str(auction_result.get("card_mission_id") or "")))
        body, _ = _gateway_result(auction_result.get("success") is True,
            str(auction_result.get("status") or "auction_confirmation_contained"),
            policy, auction_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": auction_result.get("answer", ""), "message": auction_result,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
            "writes": auction_result.get("writes_farm_data") is True})
        return body, auction_status if delivery.get("success") else 202

    protected_result, protected_status = handle_protected_action_input(parsed,gateway_authority)
    if protected_result.get("handled"):
        parsed = _retained_callback_delivery_parsed(parsed,protected_result)
        from modules.oom_sakkie.herdmaster_litter_weaning_runtime import weaning_delivery_input
        parsed = weaning_delivery_input(parsed, protected_result)
        from modules.oom_sakkie.herdmaster_litter_first_treatment_runtime import first_treatment_delivery_input
        parsed = first_treatment_delivery_input(parsed, protected_result)
        delivery=({"success":True,"telegram_sends":0,"telegram_edits":0,"status":"protected_replay_noop"}
          if protected_result.get("suppress_owner_delivery") or not protected_result.get("answer") else deliver_family_result(
            parsed,protected_result,specialist=str(protected_result.get("specialist") or "HERDMASTER"),
            mission_id=str(protected_result.get("mission_id") or ""),
            card_mission_id=str(protected_result.get("card_mission_id") or protected_result.get("mission_id") or "")))
        if protected_result.get("callback_token") and not protected_result.get("suppress_owner_delivery"):
            delivery=_bind_protected_preview_card(protected_result,delivery)
        body,_=_gateway_result(protected_result.get("success") is True,
          str(protected_result.get("status") or "protected_action_contained"),policy,protected_status)
        body.update({"telegram_user_id":parsed["telegram_user_id"],"telegram_chat_id":parsed["telegram_chat_id"],
          "text":parsed["text"],"answer":protected_result.get("answer","") ,"message":protected_result,
          "delivery":delivery,"records_audit_trace":True,"reply_transport":"backend_handles_owner_task_delivery",
          "sends_telegram":int(delivery.get("telegram_sends") or 0)>0,"writes":protected_result.get("writes_farm_data") is True})
        return body,(protected_status if delivery.get("success") else
          503 if protected_result.get("success") is True else 202)

    active_manager_question = (load_active_manager_question(parsed)
                               if gateway_authority is not None else None)
    if isinstance(active_manager_question, dict) and active_manager_question.get("load_unavailable"):
        logging.getLogger(__name__).warning("manager_question_context_unavailable: %s",
            active_manager_question.get("load_failure_class", "unknown"))
        result = {"handled": True, "success": False,
            "status": "manager_question_context_unavailable",
            "answer": ("I received your message, but I cannot read the farm-question "
                       "context right now. I have not answered it or changed any farm record."),
            "writes_farm_data": False, "hardware_commands": 0}
        # A notice is not the request's answer. Give it a separate delivery
        # identity so retries suppress the notice without consuming recovery.
        notice_id = mission_identity(parsed, "OOM_SAKKIE") + ":CONTEXT-UNAVAILABLE"
        try:
            delivery = deliver_family_result(parsed, result, specialist="OOM_SAKKIE",
                mission_id=notice_id, card_mission_id=notice_id)
        except Exception:
            delivery = {"success": False, "status": "context_notice_delivery_unproven",
                "telegram_sends": 0, "telegram_edits": 0,
                "provider_effects_unknown": True, "do_not_retry_automatically": True}
        body, _ = _gateway_result(False, "manager_question_context_unavailable", policy, 503)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": result["answer"], "message": result, "delivery": delivery,
            "records_audit_trace": delivery.get("success") is True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0, "writes": False})
        return body, 200 if delivery.get("success") else 503
    semantic_policy = semantic_front_door_policy(source)
    semantic_authoritative = bool(gateway_authority is not None and semantic_policy.get("enabled"))
    try:
        if gateway_authority is not None and active_manager_question:
            from modules.oom_sakkie.semantic_front_door import load_bounded_owner_context
            semantic = interpret_owner_message(parsed, environ=source,
                context_loader=lambda inbound: semantic_context_with_manager_question(
                    inbound, base_context_loader=load_bounded_owner_context,
                    question=active_manager_question))
        else:
            semantic = interpret_owner_message(parsed, environ=source) if gateway_authority is not None else None
    except ModelBudgetError as exc:
        result = model_budget_denial_result(exc.status, parsed.get("output_language") or family_principal.language)
        try:
            delivery = deliver_family_result(parsed, result, specialist="OOM_SAKKIE")
        except Exception:
            delivery = {"success": False, "status": "budget_notice_delivery_unproven",
                "telegram_sends": 0, "telegram_edits": 0,
                "provider_effects_unknown": True, "do_not_retry_automatically": True}
        body, _ = _gateway_result(False, result["status"], policy, 200)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": result["answer"], "message": result, "delivery": delivery,
            "model_budget_denied": True, "request_interpreted": False,
            "records_audit_trace": delivery.get("success") is True and bool(delivery.get("telegram_message_id")),
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
            "writes": False, "hardware_commands": 0})
        return body, 200 if delivery.get("success") else 503
    if semantic is not None:
        parsed = {**parsed, "semantic": semantic.as_hint()}
    elif semantic_authoritative:
        # A failed authoritative interpretation is not permission to fall into
        # legacy operational context or guess a different farm capability.
        af = str(parsed.get("output_language") or "en").casefold().startswith("af")
        question = ("Ek kon hierdie versoek nie betroubaar vertolk nie. Kan jy die vraag weer stuur?" if af else
                    "I could not interpret this request reliably. Could you send the question again?")
        clarification = build_owner_clarification({**parsed, "semantic": {
            "language": "af" if af else "en", "clarification_question": question}})
        return _protected_gateway_response(parsed, policy,
            {**clarification, "specialist": "OOM_SAKKIE"}, 200)

    if purpose_applicable(parsed, semantic):
        result, status = handle_purpose_message(parsed, gateway_authority, semantic=semantic)
        return _protected_gateway_response(parsed, policy, result, status)

    treatment_result, treatment_status = handle_litter_first_treatment_message(parsed, gateway_authority)
    if treatment_result.get("handled"):
        return _protected_gateway_response(parsed, policy, treatment_result, treatment_status)

    from modules.oom_sakkie.herdmaster_litter_weaning_runtime import handle_litter_weaning_message
    weaning_result, weaning_status = handle_litter_weaning_message(parsed, gateway_authority)
    if weaning_result.get("handled"):
        return _protected_gateway_response(parsed, policy, weaning_result, weaning_status)

    documents_result, documents_status = handle_documents_green_request(parsed, environ=source)
    if documents_result.get("handled"):
        delivery = deliver_family_result(parsed, documents_result, specialist="DOCUMENTS",
            mission_id=str(documents_result.get("mission_id") or ""),
            card_mission_id=str(documents_result.get("card_mission_id") or ""))
        if documents_result.get("callback_token"):
            delivery = _bind_protected_preview_card(documents_result, delivery)
        body, _ = _gateway_result(documents_result.get("success") is True,
            str(documents_result.get("status") or "documents_green_request_contained"),
            policy, documents_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": documents_result.get("answer", ""), "message": documents_result,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
            "writes": False})
        return body, documents_status if delivery.get("success") else 202

    beacon_result, beacon_status = handle_beacon_request(parsed, gateway_authority)
    if beacon_result.get("handled"):
        delivery = ({"success": True, "telegram_sends": 0, "telegram_edits": 0,
                     "status": "authenticated_internal_delivery_disabled",
                     "provider_mutations": 0}
                    if delivery_disabled_proof else
                    {"success": True, "telegram_sends": 0, "telegram_edits": 0,
                     "status": "owner_delivery_suppressed_replay"}
                    if beacon_result.get("suppress_owner_delivery") else
                    deliver_family_result(parsed, beacon_result,
                        specialist=str(beacon_result.get("specialist") or "BEACON"),
                        mission_id=str(beacon_result.get("mission_id") or ""),
                        card_mission_id=str(beacon_result.get("card_mission_id") or "")))
        if beacon_result.get("callback_token") and not delivery_disabled_proof and not beacon_result.get("suppress_owner_delivery"):
            delivery=_bind_protected_preview_card(beacon_result,delivery)
        body, _ = _gateway_result(delivery.get("success") is True,
            str(beacon_result.get("status") or "beacon_request_contained"), policy, beacon_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": beacon_result.get("answer", ""), "message": beacon_result,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
            "delivery_disabled_internal_proof": delivery_disabled_proof,
            "writes": False})
        return body, beacon_status if delivery.get("success") else 202
    if delivery_disabled_proof:
        body, _ = _gateway_result(False, "delivery_disabled_proof_semantic_unresolved", policy, 422)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": "", "delivery": {"success": True,
                "status": "authenticated_internal_delivery_disabled",
                "telegram_sends": 0, "telegram_edits": 0, "provider_mutations": 0},
            "records_audit_trace": False,
            "reply_transport": "authenticated_internal_delivery_disabled",
            "delivery_disabled_internal_proof": True, "sends_telegram": False,
            "writes": False})
        return body, 422

    breeding_result, breeding_status = handle_grouped_breeding_message(parsed, gateway_authority)
    if breeding_result.get("handled"):
        delivery = ({"success": True, "telegram_sends": 0, "telegram_edits": 0,
                     "status": "owner_delivery_suppressed_replay"}
            if breeding_result.get("suppress_owner_delivery") else
            deliver_family_result(parsed, breeding_result, specialist="HERDMASTER",
            mission_id=str(breeding_result.get("mission_id") or ""),
            card_mission_id=str(breeding_result.get("card_mission_id") or ""))
            if breeding_result.get("answer") else {"success": False, "telegram_sends": 0, "telegram_edits": 0})
        if not breeding_result.get("suppress_owner_delivery"):
            delivery = _bind_protected_preview_card(breeding_result, delivery)
        body, _ = _gateway_result(delivery.get("success") is True,
            str(breeding_result.get("status") or "contained"), policy, breeding_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"], "telegram_chat_id": parsed["telegram_chat_id"],
            "text": parsed["text"], "answer": breeding_result.get("answer", ""), "message": breeding_result,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        return body, breeding_status if delivery.get("success") else 202

    # Exact governed Mixer presence belongs to its specialist-bound pending
    # context, never to an older manager water question. Resolve it before the
    # broad manager-question continuation while retaining every check inside
    # the operational specialist handler.
    operational_result, operational_status = ({"handled": False}, 200)
    if is_exact_fertilizer_commissioning_request(parsed) or is_exact_borehole_instruction(parsed):
        operational_result, operational_status = handle_operational_specialist_message(
            parsed, gateway_authority,
        )
        if (operational_result.get("handled")
                and str(operational_result.get("status") or "") == "specialist_accepted"
                and str(operational_result.get("next_specialist_step") or "") ==
                    "supervised_fertilizer_mixer_proof"):
            # This exact phrase is the protected commissioning front door.  Do
            # not carry its accepted readback through the generic contextual
            # delivery path: turn it into the bound claim/card here, before an
            # old manager context can project a plain reply.
            from modules.oom_sakkie.rootline_fertilizer_commissioning_runtime import (
                execute_fertilizer_commissioning_under_standing_authority,
            )
            preview = execute_fertilizer_commissioning_under_standing_authority(
                owner_result=operational_result, parsed=parsed,
                gateway_authority=gateway_authority)
            operational_result = {**operational_result, **preview,
                "mission_id": preview.get("mission_id") or operational_result.get("mission_id"),
                "card_mission_id": preview.get("card_mission_id") or operational_result.get("card_mission_id"),
                "specialist_identity": "ROOTLINE"}
            delivery = deliver_family_result(
                parsed, operational_result, specialist="ROOTLINE",
                mission_id=str(operational_result.get("mission_id") or ""),
                card_mission_id=str(operational_result.get("card_mission_id") or ""))
            delivery = _bind_protected_preview_card(operational_result, delivery)
            body, _ = _gateway_result(delivery.get("success") is True,
                str(operational_result.get("status") or "contained"), policy,
                operational_status)
            body.update({"telegram_user_id": parsed["telegram_user_id"],
                "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
                "answer": operational_result.get("answer", ""),
                "message": operational_result, "delivery": delivery,
                "records_audit_trace": True,
                "reply_transport": "backend_handles_owner_task_delivery",
                "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
                "writes": False})
            return body, operational_status if delivery.get("success") else 202

    manager_reply, manager_reply_status = (({"handled": False}, 200)
        if operational_result.get("handled") else handle_manager_question_reply(
            parsed, gateway_authority, semantic, question=active_manager_question))
    if manager_reply.get("handled"):
        # A retained answer can produce a specialist preview or a missing-fact
        # question. Its receipt proves intake, not completion of that action.
        # Keep the existing HERDMASTER delivery/card binding contract so a
        # refreshed daily brief cannot hide the required next step.
        if (manager_reply.get("tool_used") == "herdmaster_health_loss_preview"
                and manager_reply.get("manager_question_status") in {
                    "manager_question_reply_recorded", "manager_question_reply_replay_recovered"}):
            return _health_gateway_response(parsed, policy, manager_reply,
                                            manager_reply_status)
        refreshed = None
        complete_receipt = (manager_reply.get("success") is True
            and (manager_reply.get("status") == "manager_question_reply_recorded"
                 or manager_reply.get("manager_question_status") ==
                    "manager_question_reply_recorded"))
        if complete_receipt:
            try:
                from modules.oom_sakkie.morning_runtime import (
                    reassess_current_brief_after_owner_answer)
                refreshed = reassess_current_brief_after_owner_answer(
                    parsed, environ=environ)
            except Exception as exc:
                refreshed = {"success": False,
                    "status": "current_brief_reassessment_contained",
                    "failure_class": exc.__class__.__name__,
                    "telegram_sends": 0, "telegram_edits": 0}
            canonical_water = manager_reply.get("canonical_observation") or {}
            if refreshed.get("success") is not True and canonical_water.get("success") is True:
                # A failed plan refresh cannot hide an independently proven
                # water receipt. Deliver its original attributable response.
                manager_reply = {**manager_reply, "rolling_current_brief": refreshed}
                refreshed = None
            else:
                manager_reply = {**manager_reply, "answer": "",
                    "suppress_owner_delivery": True,
                    "rolling_current_brief": refreshed}
        delivery = (refreshed if refreshed is not None else
                    {"success": True, "telegram_sends": 0, "telegram_edits": 0,
                     "status": "owner_delivery_suppressed_replay"}
                    if manager_reply.get("suppress_owner_delivery") else
                    deliver_family_result(parsed, manager_reply,
                        specialist=str(manager_reply.get("specialist_identity") or "OOM_SAKKIE"),
                        mission_id=str(manager_reply.get("mission_id") or ""),
                        card_mission_id=str(manager_reply.get("card_mission_id") or "")))
        body, _ = _gateway_result(delivery.get("success") is True,
            str(manager_reply.get("status") or "manager_question_contained"),
            policy, manager_reply_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": manager_reply.get("answer", ""), "message": manager_reply,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        return body, manager_reply_status if delivery.get("success") else 202

    # An exact Mixer commissioning-presence reply belongs to the already-bound
    # specialist lifecycle.  Resolve that lifecycle before the broader owner
    # operational continuation reader, which may contain old irrigation
    # context.  All actor, chat, chronology, mission and digest checks remain
    # inside the specialist handler; this grants no generic stale-context path.
    continuation_result, continuation_status = ({"handled": False}, 200)
    if not operational_result.get("handled"):
        continuation_result, continuation_status = handle_owner_operational_continuation(
            parsed, gateway_authority,
        )
    if continuation_result.get("handled"):
        delivery = ({"success": True, "telegram_sends": 0, "telegram_edits": 0,
                     "status": "owner_delivery_suppressed_replay_or_metadata"}
                    if continuation_result.get("suppress_owner_delivery") else
                    deliver_family_result(parsed, continuation_result, specialist="ROOTLINE",
                        mission_id=str(continuation_result.get("mission_id") or ""),
                        card_mission_id=str(continuation_result.get("card_mission_id") or "")))
        body, _ = _gateway_result(delivery.get("success") is True,
            str(continuation_result.get("status") or "contained"), policy, continuation_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": continuation_result.get("answer", ""), "message": continuation_result,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        return body, 200 if delivery.get("success") else 202

    if not operational_result.get("handled"):
        operational_result, operational_status = handle_operational_specialist_message(
            parsed, gateway_authority,
        )
    if operational_result.get("handled"):
        if (str(operational_result.get("status") or "") == "specialist_accepted"
                and str(operational_result.get("next_specialist_step") or "") ==
                    "supervised_fertilizer_mixer_proof"):
            from modules.oom_sakkie.rootline_fertilizer_commissioning_runtime import (
                execute_fertilizer_commissioning_under_standing_authority,
            )
            continued = execute_fertilizer_commissioning_under_standing_authority(
                owner_result=operational_result, parsed=parsed,
                gateway_authority=gateway_authority)
            operational_result = {**operational_result, **continued,
                "mission_id": continued.get("mission_id") or operational_result.get("mission_id"),
                "card_mission_id": continued.get("card_mission_id") or operational_result.get("card_mission_id"),
                "specialist_identity": "ROOTLINE"}
        answer = str(operational_result.get("answer") or "")
        if str(operational_result.get("status") or "") == "waiting_for_input":
            if not answer.strip() or operational_result.get("question_count") != 1:
                operational_result = {**operational_result,
                    "success": False, "status": "operational_waiting_question_invalid",
                    "answer": ("<b>OOM SAKKIE — FOLLOW-UP CONTAINED</b>\n\n"
                               "I retained your reply, but could not prove the one remaining question. "
                               "No farm or hardware action was taken."),
                    "requires_visible_notification": True, "question_count": 0}
            else:
                operational_result = {**operational_result,
                    "requires_visible_notification": True}
            answer = str(operational_result.get("answer") or "")
        delivery = ({"success": True, "telegram_sends": 0, "telegram_edits": 0,
                     "status": "owner_delivery_not_required"}
                    if not answer and not operational_result.get("requires_visible_notification")
                    else deliver_family_result(
                        parsed, operational_result,
                        specialist=str(operational_result.get("specialist_identity") or "OOM_SAKKIE"),
                        mission_id=str(operational_result.get("mission_id") or ""),
                        card_mission_id=str(operational_result.get("card_mission_id") or "")))
        delivery = _bind_protected_preview_card(operational_result, delivery)
        body, _ = _gateway_result(
            delivery.get("success") is True,
            str(operational_result.get("status") or "contained"), policy, operational_status,
        )
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": answer, "message": operational_result, "delivery": delivery,
            "records_audit_trace": True, "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        body["writes"] = operational_result.get("writes_farm_data")
        body["writes_unknown"] = operational_result.get("writes_farm_data_unknown") is True
        return body, 200 if delivery.get("success") else 202

    weight_result, weight_status = handle_grouped_weight_message(parsed, gateway_authority)
    if weight_result.get("handled"):
        delivery = (deliver_family_result(parsed, weight_result, specialist="HERDMASTER",
            mission_id=str(weight_result.get("mission_id") or ""),
            card_mission_id=str(weight_result.get("card_mission_id") or ""))
            if weight_result.get("answer") else {"success": False, "telegram_sends": 0, "telegram_edits": 0})
        delivery = _bind_protected_preview_card(weight_result, delivery)
        body, _ = _gateway_result(delivery.get("success") is True,
            str(weight_result.get("status") or "contained"), policy, weight_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"], "telegram_chat_id": parsed["telegram_chat_id"],
            "text": parsed["text"], "answer": weight_result.get("answer", ""), "message": weight_result,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        return body, weight_status if delivery.get("success") else 202

    litter_result, litter_status = handle_farrowing_litter_message(parsed, gateway_authority)
    if litter_result.get("handled"):
        delivery = deliver_family_result(parsed, litter_result, specialist="HERDMASTER",
            mission_id=str(litter_result.get("mission_id") or ""),
            card_mission_id=str(litter_result.get("card_mission_id") or ""))
        delivery = _bind_protected_preview_card(litter_result, delivery)
        body, _ = _gateway_result(delivery.get("success") is True,
            str(litter_result.get("status") or "farrowing_litter_contained"), policy, litter_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": litter_result.get("answer", ""), "message": litter_result,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        return body, litter_status if delivery.get("success") else 202

    # A validated information request cannot become an owner health report
    # because its short answer happens to match a legacy intake phrase.
    if semantic_authoritative and (parsed.get("semantic") or {}).get("read_query"):
        health_result, health_status = {"handled": False}, 200
    else:
        health_result, health_status = handle_authenticated_health_loss_message(
            parsed,
            gateway_authority,
        )
    if health_result.get("handled"):
        answer = str(health_result.get("answer") or "")
        if not answer and health_result.get("success") is not True:
            answer = ("⚠️ <b>HERDMASTER FOLLOW-UP CONTAINED</b>\n\n"
                      "Your message reached Oom Sakkie, but safe HERDMASTER processing was not proven. "
                      "Nothing was recorded; one technical follow-up is required.")
            health_result = {**health_result, "answer": answer,
                             "status": str(health_result.get("status") or "contained")}
        return _health_gateway_response(parsed, policy, health_result, health_status)

    herd_request, herd_request_status = handle_herdmaster_request(parsed, gateway_authority)
    if herd_request.get("handled"):
        if not str(herd_request.get("answer") or "").strip() and not herd_request.get("suppress_owner_delivery"):
            herd_request = {**herd_request,
                "answer": ("<b>HERDMASTER — BREEDING PLAN WAITING</b>\n\n"
                           "I could not refresh the current canonical breeding evidence. "
                           "No mating or farm record was changed. Oom Sakkie will reassess "
                           "when current herd evidence is available.")}
        delivery = deliver_family_result(parsed, herd_request, specialist="HERDMASTER",
            mission_id=str(herd_request.get("mission_id") or ""),
            card_mission_id=str(herd_request.get("card_mission_id") or ""),
            delivery_retry_authority=delivery_retry_authority_for(herd_request, parsed=parsed))
        body, _ = _gateway_result(bool(herd_request.get("success")),
            str(herd_request.get("status") or "herdmaster_request_contained"),
            policy, herd_request_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": herd_request.get("answer", ""), "message": herd_request,
            "delivery": delivery, "records_audit_trace": True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        return body, herd_request_status if delivery.get("success") else 202

    manager_result, manager_status = handle_farm_manager_round(parsed, gateway_authority)
    if manager_result.get("handled"):
        answer = str(manager_result.get("answer") or "")
        persistence_failed = manager_result.get("status") == "farm_manager_round_persistence_unproven"
        if persistence_failed:
            delivery = _deliver_farm_persistence_failure(parsed, manager_result)
        else:
            delivery = deliver_family_result(parsed, manager_result, specialist="OOM_SAKKIE",
                mission_id=str(manager_result.get("mission_id") or ""),
                card_mission_id=str(manager_result.get("card_mission_id") or "")) \
                if manager_result.get("success") else {"success": False, "telegram_sends": 0}
        body, _ = _gateway_result(bool(manager_result.get("success")),
            str(manager_result.get("status") or "farm_manager_contained"), policy, manager_status)
        body.update({"telegram_user_id": parsed["telegram_user_id"],
            "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed["text"],
            "answer": answer, "message": manager_result, "delivery": delivery,
            "records_audit_trace": manager_result.get("records_audit_trace") is True
                or manager_result.get("success") is True,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        if persistence_failed:
            body["audit_trace_status"] = "unproven"
            body["failure_notice_delivery_confirmed"] = bool(
                delivery.get("success") is True and delivery.get("telegram_message_id"))
            return body, manager_status
        return body, manager_status if delivery.get("success") else 202

    if farm_manager_principal:
        return _family_gateway_response(parsed, family_principal, policy)

    service_payload = {
        "text": parsed["text"],
        "channel": "telegram_read_only",
        "session_id": parsed["session_id"],
        "authenticated_owner": TELEGRAM_OWNER_AUTHORITY,
        "gateway_authority": gateway_authority,
    }
    if semantic_authoritative:
        service_payload.update({"semantic": parsed.get("semantic") or {},
                                "semantic_authoritative": True})
    message_result, message_status = handle_message(service_payload)
    if (gateway_authority is not None
            and message_result.get("needs_clarification") is True
            and not str(message_result.get("tool_used") or "").strip()):
        message_result = build_owner_clarification(parsed)
        message_status = 200
    rootline_auth_denied = (
        message_result.get("tool_used") == "rootline_water_energy_plan"
        and message_result.get("success") is not True
    )
    response_status = (
        "protected_reader_authentication_denied"
        if rootline_auth_denied
        else "answered"
    )
    response_code = 403 if rootline_auth_denied else message_status
    trace_store = message_result.get("trace_store") or {}
    body, _ = _gateway_result(
        bool(message_result.get("success")),
        response_status,
        policy,
        response_code,
    )
    body.update({
        "telegram_user_id": parsed["telegram_user_id"],
        "telegram_chat_id": parsed["telegram_chat_id"],
        "text": parsed["text"],
        "answer": message_result.get("answer", ""),
        "message": message_result,
        "records_audit_trace": trace_store.get("stored") is True,
        "audit_trace_status": str(trace_store.get("status") or "not_written"),
        "reply": {
            "chat_id": parsed["telegram_chat_id"],
            "text": message_result.get("answer", ""),
            "parse_mode": None,
            "sends_telegram": False,
        },
    })
    durable_delivery_ready = bool(str(os.environ.get("DATABASE_URL") or "").strip()
                                  and str(parsed.get("provider_message_id") or "").strip()
                                  and str(parsed.get("provider_timestamp") or "").strip())
    if (body.get("success") or message_result.get("answer_available") is True) and str(body.get("answer") or "").strip() and durable_delivery_ready:
        specialist = str(message_result.get("tool_used") or "OOM_SAKKIE").upper()
        delivery = deliver_family_result(
            parsed, message_result, specialist=specialist,
            mission_id=str(message_result.get("mission_id") or ""),
            card_mission_id=str(message_result.get("card_mission_id") or ""))
        body.update({"delivery": delivery,
            "reply_transport": "backend_handles_owner_task_delivery",
            "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0})
        if not delivery.get("success"):
            if require_backend_delivery:
                body["success"] = False
            return body, 202
    elif require_backend_delivery and body.get("success") and str(body.get("answer") or "").strip():
        body.update({"success": False, "status": "telegram_direct_durable_delivery_unavailable",
            "reply_transport": "backend_delivery_required",
            "delivery": {"success": False, "status": "durable_delivery_unavailable",
                         "telegram_sends": 0, "telegram_edits": 0,
                         "delivery_definitely_not_sent": True}})
        return body, 503
    return body, response_code


def _family_gateway_response(parsed, principal, policy):
    """Use the restricted family surface only after operational routes decline."""
    observation_adapter = (_farm_manager_operational_fallback
        if principal.role is FamilyRole.FARM_MANAGER else herdmaster_family_observation)
    family_result, family_status = handle_family_runtime_message(parsed, principal,
        summary_loader=load_family_summary,
        observation_adapter=observation_adapter,
        contextual_loader=load_family_question,
        contextual_adapter=retain_family_question_reply,
        rootline_adapter=rootline_family_handoff,
        rootline_preview_adapter=prepare_family_rootline_preview,
        replay_store=family_replay_store)
    delivery = (deliver_family_result(parsed, family_result, specialist="OOM_SAKKIE_FAMILY")
                if str(family_result.get("answer") or "").strip()
                else {"success": True, "status": "family_private_denial_no_delivery",
                      "telegram_sends": 0, "telegram_edits": 0})
    body, _ = _gateway_result(family_result.get("success") is True,
        str(family_result.get("status") or "family_request_contained"), policy, family_status)
    body.update({"message": family_result, "answer": family_result.get("answer", ""),
        "delivery": delivery,
        "records_audit_trace": family_result.get("audit_trace_recorded") is True,
        "reply_transport": "backend_handles_family_delivery",
        "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
        "writes": family_result.get("writes_farm_data") is True,
        "hardware_commands": int(family_result.get("hardware_commands") or 0),
        "physical_controls_enabled": int(family_result.get("hardware_commands") or 0) > 0})
    if family_result.get("callback_token"):
        body["preview_card_bound"] = bind_family_rootline_preview_card(family_result, delivery)
    return body, family_status if delivery.get("success") else 202


def _deliver_farm_persistence_failure(parsed, result):
    """One separately bound notice; never turn a failed report into success."""
    from modules.oom_sakkie.family_message_lifecycle import _event_store

    def durable_store(action, identity, payload):
        saved = _event_store(action, identity, payload)
        if action == "record" and (not isinstance(saved, dict) or saved.get("success") is not True):
            raise RuntimeError("farm_failure_notice_persistence_unproven")
        return saved

    try:
        return deliver_family_result(parsed, result, specialist="OOM_SAKKIE",
            mission_id=str(result.get("mission_id") or ""),
            card_mission_id=str(result.get("card_mission_id") or ""),
            event_store=durable_store)
    except Exception:
        # A provider call may already have happened. Keep the durable attempt
        # for reconciliation; no retry authority is granted by this response.
        return {"success": False, "status": "farm_failure_notice_unconfirmed",
            "telegram_sends": 0, "telegram_edits": 0,
            "provider_effects_unknown": True, "do_not_retry_automatically": True}


def _farm_manager_operational_fallback(*, parsed, principal, capability, replay_identity):
    """Never revive the observation-only lane for an authenticated farm manager."""
    afrikaans = str(principal.language or "").casefold().startswith("af")
    answer = ("Een vraag: Watter plaas- of besproeiingshandeling wil jy hê Oom Sakkie moet hanteer?"
              if afrikaans else
              "One question: Which farm or irrigation action should Oom Sakkie handle?")
    return {"success": True, "status": "farm_manager_operational_clarification_required",
        "answer": answer, "question_count": 1, "writes_farm_data": False,
        "animal_mutations": 0, "hardware_commands": 0,
        "protected_actions_performed": False, "legacy_observation_path_used": False}


def _controller_reading(execution, key, state):
    from modules.telemetry.rootline_irrigation_lifecycle import controller_readback_time
    from zoneinfo import ZoneInfo
    at = controller_readback_time(execution, key, state)
    if at is None:
        return ""
    return at.astimezone(ZoneInfo("Africa/Johannesburg")).strftime("%Y-%m-%d %H:%M:%S SAST")


def _rootline_irrigation_start_summary(zone, execution):
    from modules.telemetry.rootline_command_acceptance import command_execution, accepted
    if command_execution(execution) and accepted(execution.get("command_on_receipt"), execution, "ON"):
        return (f"<b>IRRIGATION COMMAND</b>\n\n{zone}: ON command accepted. "
            f"Planned programme: {int(execution.get('planned_runtime_seconds') or 0)//60} minutes. "
            "ROOTLINE owns the scheduled OFF command. Physical switch state and water delivery are unverified.")
    observed = _controller_reading(execution, "start_evidence", "ON")
    lines = ["<b>IRRIGATION CONTROLLER</b>", "",
             f"{zone}: controller ON observed at {observed}." if observed else
             f"{zone}: start reported; a timestamped controller ON reading is unavailable."]
    limit = execution.get("planned_runtime_seconds")
    if type(limit) is int and limit > 0:
        minutes, seconds = divmod(limit, 60)
        lines.append(f"Configured segment limit: {minutes}m {seconds}s.")
    lines.append("This start report does not establish the current controller state. Shutdown requires a separate verified OFF reading. Water flow and elapsed watering time are not measured by this controller reading.")
    return "\n".join(lines)


def _rootline_irrigation_completion_summary(zone, execution):
    """Describe observed controller state without promoting a planned limit to flow evidence."""
    from modules.telemetry.rootline_command_acceptance import duty_closed
    if duty_closed(execution):
        status = "The command programme completed." if execution.get("command_job_completed") is True else "The command programme remains incomplete; ROOTLINE owns the follow-up."
        return (f"<b>IRRIGATION COMMAND</b>\n\n{zone}: OFF command accepted. {status} "
            "Physical switch state, water flow and delivered volume are unverified.")
    stopped = _controller_reading(execution, "shutdown_evidence", "OFF")
    started = _controller_reading(execution, "start_evidence", "ON")
    lines = ["<b>IRRIGATION CONTROLLER</b>", "",
             f"{zone}: controller OFF verified at {stopped}." if stopped else
             f"{zone}: completion reported; a timestamped controller OFF reading is unavailable."]
    if started:
        lines.append(f"Controller ON was observed at {started}.")
    lines.append("These are controller reading times. Actual watering duration and delivered volume are unverified.")
    if execution.get("job_completed") is False:
        lines.append("The full watering job remains incomplete; ROOTLINE owns the follow-up.")
    if execution.get("fertilizer_delivery_verified") is True:
        injections = execution.get("verified_fertilizer_injection_count")
        mixes = execution.get("verified_fertilizer_mixing_count")
        if isinstance(injections, int):
            lines.append(f"Verified fertilizer injections: {injections}.")
        if isinstance(mixes, int):
            lines.append(f"Verified mixing cycles: {mixes}.")
    return "\n".join(lines)


def _rootline_irrigation_stopped_summary(zone, execution):
    observed = _controller_reading(execution, "shutdown_evidence", "OFF")
    reason = ("rain arrived" if execution.get("reason") == "active_weather_rain_hold"
        else "current weather evidence could not safely support continued watering")
    lines = ["<b>IRRIGATION STOPPED</b>", "", f"{zone}: stopped because {reason}."]
    if observed:
        lines.append(f"Controller OFF verified at {observed}.")
    lines.append("The watering objective remains incomplete. Actual watering duration and delivered volume are unverified.")
    lines.append("ROOTLINE will reassess weather and need automatically, using only the next permitted irrigation opportunity. No owner action is required.")
    return "\n".join(lines)


def _canonical_rootline_plan_receipt(current):
    """Bind scheduled work to the already-current Water & Energy Plan rail."""
    value = current if isinstance(current, dict) else {}
    canonical = value.get("canonical_plan")
    plan = ({"daily_plan_id": canonical.get("plan_id"),
        "operating_date": value.get("operating_date"),
        "generation": canonical.get("generation"),
        "evidence_sha256": canonical.get("evidence_sha256")}
        if isinstance(canonical, dict) else {})
    required = ("daily_plan_id", "operating_date", "generation", "evidence_sha256")
    proven = (value.get("success") is True and isinstance(canonical, dict)
        and all(plan.get(key) not in (None, "") for key in required))
    return {"success": proven, "status": "canonical_rootline_plan_bound",
        "created": False, "readback_bound": proven, "daily_plan": plan}


def handle_rootline_reassessment_trigger(payload, headers=None, environ=None, *, specialist_loader=None,
                                         state_store=None, family_delivery=None, schedule_store=None,
                                         scheduler_now=None, execution_cycle=None,
                                         managed_device_cycle=None, daily_plan_generator=None,
                                         active_supervision_cycle=None, equipment_notification_cycle=None,
                                         provider_notification_cycle=None, input_notification_cycle=None,
                                         short_auxiliary_supervision_cycle=None, routine_plan=False,
                                         supervision_clock=None, parent_deadline_store=None, parent_deadline_wait=None):
    """Run one authenticated scheduled/evidence-change reassessment via the existing family rail."""
    source = environ if environ is not None else os.environ
    policy = telegram_gateway_policy(source)
    if not policy["enabled"] or not _token_matches(headers or {}, environ=source):
        return _gateway_result(False, "rootline_reassessment_auth_denied", policy, 403)
    if str((payload or {}).get("scheduler_identity") or "").strip():
        scheduled_owner = str((payload or {}).get("owner_user_id") or "").strip()
        scheduled_chat = str((payload or {}).get("chat_id") or "").strip()
        scheduled_principal = resolve_family_principal({
            "telegram_user_id": scheduled_owner, "telegram_chat_id": scheduled_chat,
            "telegram_chat_type": "private"}, source)
        if (scheduled_owner != scheduled_chat
                or scheduled_owner not in _allowed_user_ids(source)
                or scheduled_principal.role is not FamilyRole.OWNER):
            return _gateway_result(False, "rootline_reassessment_owner_binding_denied", policy, 403)
        from modules.oom_sakkie.automatic_reassessment_scheduler import run_due_reassessment
        from modules.telemetry.rootline_cycle_budget import (
            CYCLE_WORK_SECONDS, REPORT_MINIMUM_SECONDS, cycle_budget, mandatory_safety,
            remaining_seconds, RootlineCycleDeadlineExceeded,
        )
        from modules.oom_sakkie.family_message_lifecycle import PROVIDER_DELIVERY_RESERVE_SECONDS
        from modules.telemetry.rootline_stage_timings import StageTimings
        stage_timings = StageTimings()
        from contextlib import nullcontext
        import time
        # Bound this actual request from entry, including elapsed safety work.
        # The existing shutdown obligations themselves retain their own bounds.
        cycle_deadline = time.monotonic()+CYCLE_WORK_SECONDS
        from concurrent.futures import ThreadPoolExecutor, wait
        from modules.oom_sakkie.daily_farm_manager import run_daily_farm_manager
        production_persistence = schedule_store is None or state_store is None
        if schedule_store is None:
            from modules.oom_sakkie.automatic_reassessment_store import automatic_reassessment_store
            schedule_store = automatic_reassessment_store
        if state_store is None:
            from modules.oom_sakkie.rootline_reassessment_store import rootline_reassessment_state_store
            state_store = rootline_reassessment_state_store
        manual_payload = {key: value for key, value in (payload or {}).items()
                          if key not in {"scheduler_identity", "specialist", "due_at", "evidence_cutoff"}}
        manual_payload["language"] = scheduled_principal.language
        base_scheduled_loader = specialist_loader
        if base_scheduled_loader is None:
            cutoff = lambda: datetime.fromisoformat(str(
                payload.get("evidence_cutoff")).replace("Z", "+00:00"))
            if production_persistence:
                from modules.oom_sakkie.rootline_operational_adapter import recover_pending_manager_rootline_observation
                from modules.telemetry.rootline_specialist_result import refresh_current_rootline_specialist_result
                def base_scheduled_loader():
                    # Evidence recovery belongs to planning, not to the safety
                    # prerequisite for an already-running canonical segment.
                    recovery = stage_timings.call("plan_manager_recovery",
                        recover_pending_manager_rootline_observation, database_url=str(
                        source.get("DATABASE_URL") or "") or None, owner_user_id=scheduled_owner,
                        chat_id=scheduled_chat, provider_message_id="3717")
                    if recovery.get("success") is not True:
                        return {"success": False, "status": str(recovery.get("status") or
                            "rootline_manager_observation_recovery_failed")}
                    return refresh_current_rootline_specialist_result(
                        now=cutoff(), evidence_cutoff=cutoff(), stage_timings=stage_timings)
            else:
                from modules.telemetry.rootline_specialist_result import build_current_rootline_specialist_result
                base_scheduled_loader = lambda: build_current_rootline_specialist_result(
                    now=cutoff(), evidence_cutoff=cutoff())
        def scheduled_loader():
            current = base_scheduled_loader()
            if not isinstance(current, dict) or current.get("success") is not True:
                return current if isinstance(current, dict) else {
                    "success": False, "status": "scheduled_reassessment_evidence_unavailable"}
            try:
                observed = datetime.fromisoformat(str(current.get("evidence_cutoff") or "").replace("Z", "+00:00"))
                requested = datetime.fromisoformat(str(payload.get("evidence_cutoff")).replace("Z", "+00:00"))
            except (AttributeError, TypeError, ValueError):
                return {"success": False, "status": "scheduled_reassessment_evidence_cutoff_unproven"}
            if observed > requested:
                return {"success": False, "status": "scheduled_reassessment_evidence_after_cutoff"}
            return current
        plan_context = {"current": None, "receipt": None, "error": None,
            "stage": "not_started", "evidence_status": "", "failure_diagnostics": None, "work_started": False}
        def daily_plan_failure(exc):
            from modules.oom_sakkie.automatic_reassessment_scheduler import safe_daily_plan_diagnostics
            from modules.telemetry.rootline_bounded_read_group import RootlineReadGroupDeadlineExceeded
            deadline = isinstance(exc, (RootlineCycleDeadlineExceeded, RootlineReadGroupDeadlineExceeded))
            stage = plan_context["stage"]
            status = ("scheduled_rootline_reporting_deadline_deferred" if deadline else
                "scheduled_rootline_plan_evidence_unavailable" if stage == "evidence_load" else
                "scheduled_rootline_daily_plan_persistence_ambiguous")
            # The production evidence loader can persist a refreshed canonical
            # plan. No failure after entering it proves that writes did not occur.
            unknown = plan_context["work_started"]
            return {"success": False, "status": status, "telegram_sends": 0,
                "hardware_commands": 0, "writes_farm_data": None if unknown else False,
                "write_state": "unknown" if unknown else "not_attempted",
                "report_effects_unknown": unknown,
                **safe_daily_plan_diagnostics({"daily_plan_stage": stage,
                    "daily_plan_status": plan_context["evidence_status"],
                    "daily_plan_error_type": type(exc).__name__,
                    "daily_plan_failure": plan_context["failure_diagnostics"]})}
        def _ensure_daily_plan():
            if plan_context["receipt"] is not None:
                return plan_context["current"], plan_context["receipt"]
            if plan_context["error"] is not None:
                raise plan_context["error"]
            try:
                # Admission uses the existing preparation allowance. A short
                # window defers before recovery, evidence or canonical writes;
                # later consumers retain this exact cached no-work decision.
                plan_context["evidence_status"] = "reporting_preparation_not_admitted"
                remaining_seconds(minimum=REPORT_MINIMUM_SECONDS)
                plan_context.update(stage="evidence_load", evidence_status="", work_started=True)
                current = scheduled_loader()
                if current.get("success") is not True:
                    plan_context["evidence_status"] = current.get("status") or current.get("reason")
                    from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
                    try:
                        plan_context["failure_diagnostics"] = sanitize_failure(current.get("failure_diagnostics"))
                    except Exception:
                        pass
                    raise RuntimeError("daily_plan_evidence_unavailable")
                remaining_seconds()
                plan_context["stage"] = "receipt_generation"
                generator = daily_plan_generator
                if generator is None:
                    receipt = _canonical_rootline_plan_receipt(current)
                else:
                    receipt = dict(generator(current) or {})
                plan_context["stage"] = "receipt_readback"
                plan = receipt.get("daily_plan")
                required = ("daily_plan_id", "operating_date", "generation", "evidence_sha256")
                if (receipt.get("success") is not True
                        or receipt.get("status") not in {"canonical_rootline_plan_bound",
                            "daily_plan_created", "daily_plan_reused"}
                        or receipt.get("readback_bound") is not True
                        or not isinstance(plan, dict)
                        or any(plan.get(key) in (None, "") for key in required)):
                    raise RuntimeError("daily_plan_persistence_unproven")
                plan_context.update({"current": current, "receipt": receipt})
                return current, receipt
            except Exception as exc:
                plan_context["error"] = exc
                raise
        def ensure_daily_plan():
            if plan_context["receipt"] is not None:
                return plan_context["current"], plan_context["receipt"]
            # Plan reads must leave the existing family provider reserve plus
            # bounded durable reassessment preparation. A deferred refresh is
            # never replaced with stale evidence or an extended request limit.
            with cycle_budget(cycle_deadline - PROVIDER_DELIVERY_RESERVE_SECONDS
                    - REPORT_MINIMUM_SECONDS):
                return _ensure_daily_plan()
        def delivery_deadline():
            from modules.telemetry.rootline_cycle_budget import work_deadline
            current_bound = work_deadline()
            return min(cycle_deadline, current_bound) if current_bound is not None else cycle_deadline
        def deliver_report(*args, **kwargs):
            remaining_seconds()
            kwargs["deadline_monotonic"] = min(kwargs.get("deadline_monotonic") or cycle_deadline, delivery_deadline())
            return (family_delivery or deliver_family_result)(*args, **kwargs)
        def recover_pending_protected_delivery():
            """Delivery-only recovery; never enters ROOTLINE execution."""
            remaining_seconds()
            deliver = deliver_report
            try:
                from modules.oom_sakkie.rootline_protected_mixer import reassess_due_mixer_presence
                from modules.oom_sakkie.protected_delivery_lifecycle import recover_protected_card
                manager_owner = str(manual_payload.get("owner_user_id") or "")
                manager_chat = str(manual_payload.get("chat_id") or "")
                preview = reassess_due_mixer_presence(owner_user_id=manager_owner,
                    private_chat_id=manager_chat, gateway_authority=issue_gateway_owner_authority(
                        manager_owner, manager_chat), now=scheduler_now)
                if preview.get("status") != "mixer_protected_preview_created":
                    return preview
                parsed_delivery = {"telegram_user_id":manager_owner,
                    "telegram_chat_id":manager_chat,
                    "provider_message_id":"scheduled:mixer:" + str(
                        manual_payload.get("trigger_id") or ""),
                    "provider_timestamp":str(manual_payload.get("trigger_timestamp") or "")}
                delivery = recover_protected_card(callback_token=preview["callback_token"],
                    preview_digest=preview["preview_digest"], owner_user_id=manager_owner,
                    private_chat_id=manager_chat, action_kind=str(preview.get("action_kind")
                        or "rootline_fertilizer_mixer_commissioning"),
                    deliver=lambda: deliver(parsed_delivery, preview, specialist="ROOTLINE",
                        mission_id=preview["mission_id"], card_mission_id=preview["card_mission_id"]))
                return {**preview, "success":delivery.get("success") is True,
                    "status":str(delivery.get("status") or preview["status"]),
                    "delivery":delivery,
                    "telegram_sends":int(delivery.get("telegram_sends") or 0)}
            except Exception:
                return {"success":False,"status":"protected_delivery_recovery_unavailable",
                    "telegram_sends":0,"hardware_commands":0,"provider_control_calls":0,
                    "writes_farm_data":False}
        def recover_delivery_after_plan():
            if production_persistence or daily_plan_generator is not None:
                try:
                    ensure_daily_plan()
                except Exception as exc:
                    return daily_plan_failure(exc)
            return recover_pending_protected_delivery()
        deliver = family_delivery or deliver_family_result
        parsed = {"telegram_user_id": str(manual_payload.get("owner_user_id") or ""),
                  "telegram_chat_id": str(manual_payload.get("chat_id") or ""),
                  "provider_message_id": f"scheduled:{manual_payload.get('trigger_id')}",
                  "provider_timestamp": str(manual_payload.get("trigger_timestamp") or "")}
        def notify(state, execution, *, retry_proof_identity=""):
            zone = {"FERTILIZER-MIXER-CH2": "Mixer", "FERTILIZER-INJECTION-CH1": "Injection"}.get(
                execution.get("auxiliary_device_id"), str(execution.get("zone_id") or "irrigation"))
            answer = ({"Started": _rootline_irrigation_start_summary(zone, execution),
                       "Completed": _rootline_irrigation_completion_summary(zone, execution),
                       "Stopped": _rootline_irrigation_stopped_summary(zone, execution),
                       "Blocked": (f"<b>IRRIGATION WAITING</b>\n\n{zone} is ready for water but cannot start: "
                                   f"{execution.get('blocker')}. No owner action is currently required. "
                                   f"ROOTLINE will reassess at {execution.get('next_reassessment_at') or 'the next automatic check'}."),
                       "Intervention": (f"<b>🚨 IRRIGATION INTERVENTION</b>\n\n{zone} is stopped, but its outcome needs confirmation."
                                        if execution.get("shutdown_verified") is True
                                        else f"<b>🚨 IRRIGATION INTERVENTION</b>\n\n{zone} shutdown is uncertain. Automatic reuse is contained and owner attention is required.")}
                      .get(state, f"{zone} irrigation: {state}."))
            if state in {"Started", "Completed", "Stopped", "Adopted"} and (execution.get("auxiliary_device_id") or execution.get("action") in {
                    "mark_borehole_active", "record_borehole_completed", "record_eskom_completed"}):
                from modules.oom_sakkie.rootline_transition_notifications import compose_transition_notice
                answer = compose_transition_notice(state, execution, language=scheduled_principal.language)
            if state in {"ProviderUnavailable", "ProviderSafety", "ProviderRestored"}:
                from modules.oom_sakkie.rootline_transition_notifications import compose_provider_notice
                answer = compose_provider_notice(state, execution, language=scheduled_principal.language)
            if state in {"ControllerOffline", "ControllerRecovered"}:
                from modules.oom_sakkie.rootline_transition_notifications import compose_controller_notice
                answer = compose_controller_notice(state, execution, language=scheduled_principal.language)
            if state in {"InputUnavailable", "InputRestored"}:
                from modules.oom_sakkie.rootline_transition_notifications import compose_input_notice
                answer = compose_input_notice(state, execution, language=scheduled_principal.language)
            if state in {"Requested", "Started", "Interrupted", "Completed", "Stopped", "Adopted"}:
                from modules.oom_sakkie.rootline_activity_presentation import activity_notice
                answer = activity_notice(state, execution, language=scheduled_principal.language)
            base_identity = str(execution.get("notification_identity")
                                or execution.get("execution_id") or "")
            event_identity = f"{base_identity}:{str(state).upper()}"
            visible = {"success": True, "status": state.lower(), "answer": answer}
            if state in {"ControllerOffline", "ControllerRecovered", "ProviderUnavailable", "ProviderSafety", "ProviderRestored", "InputUnavailable", "InputRestored", "Requested", "Started", "Interrupted", "Completed", "Stopped", "Adopted"}:
                visible.update(recipient_render_contract="specialist_structured_recipient_v1",
                    recipient_language=scheduled_principal.language)
            retry_authority = None
            if retry_proof_identity:
                from modules.oom_sakkie.delivery_retry_authority import issue_delivery_retry_authority
                from modules.oom_sakkie.family_message_lifecycle import localize_recipient_result
                from modules.oom_sakkie.family_presentation import envelope
                localized = localize_recipient_result(parsed, visible, "ROOTLINE")
                retry_authority = issue_delivery_retry_authority(mission_id=event_identity,
                    card_mission_id=event_identity, text=envelope(localized.get("answer")),
                    proof_identity=retry_proof_identity)
            delivery = deliver(parsed, visible, specialist="ROOTLINE",
                mission_id=event_identity, card_mission_id=event_identity,
                deadline_monotonic=delivery_deadline(), delivery_retry_authority=retry_authority)
            return {**delivery,
                "provider_delivery_confirmed": bool(delivery.get("telegram_message_id"))
                    and (delivery.get("success") is True
                         or delivery.get("provider_delivery_confirmed") is True),
                "provider_delivery_ambiguous": "ambiguous" in str(delivery.get("status") or ""),
                "provider_message_id": str(delivery.get("telegram_message_id") or "")}
        current_plan_result = {}
        @stage_timings.stage("current_plan")
        def current_plan_report(supervision):
            remaining_seconds(minimum=5)
            if production_persistence or daily_plan_generator is not None:
                try:
                    current, receipt = ensure_daily_plan()
                except Exception as exc:
                    return {**daily_plan_failure(exc),
                        "plan_delivery_status": "current_irrigation_plan_delivery_unconfirmed"}
            else:
                try:
                    plan_context["stage"] = "evidence_load"
                    current, receipt = scheduled_loader(), {"created": False, "daily_plan": {}}
                except Exception as exc:
                    return {**daily_plan_failure(exc),
                        "plan_delivery_status": "current_irrigation_plan_delivery_unconfirmed"}
            from modules.oom_sakkie.rootline_daily_presentation import _fresh_result
            if not _fresh_result(current, scheduler_now or datetime.now(timezone.utc)):
                return {"success": False, "status": "scheduled_rootline_plan_evidence_stale",
                    "telegram_sends": 0, "writes_farm_data": False,
                    "plan_delivery_status": "current_irrigation_plan_delivery_unconfirmed"}
            # A missing warning is not proof of recovery. This records only
            # the check outcome, never relay state, watering or resumed work.
            current = {**current, "control_check": {
                "contract_version": "rootline_control_check.v1",
                "source": "scheduled_rootline_supervision",
                "success": supervision.get("success") is True,
                "status": str(supervision.get("execution_status") or supervision.get("status") or ""),
                "observed_at": (scheduler_now or datetime.now(timezone.utc)).isoformat(),
                "result_id": str(current.get("result_id") or ""),
            }}
            if supervision.get("success") is not True:
                text = str(supervision.get("execution_status") or supervision.get("status") or "")
                current = {**current, "control_observation": (
                    "deadline_deferred" if "deadline" in text else "unverified")}
            value, status = handle_rootline_reassessment_trigger(manual_payload,
                headers=headers, environ=source, specialist_loader=lambda: current,
                state_store=state_store, family_delivery=deliver_report,
                routine_plan=True, scheduler_now=scheduler_now or datetime.now(timezone.utc))
            proof = value.get("delivery") or {}
            recorded = value.get("delivery_record") or {}
            confirmed = bool(proof.get("telegram_message_id") and (
                proof.get("success") is True or proof.get("provider_delivery_confirmed") is True))
            delivery_status = ("delivered_current_irrigation_plan" if confirmed else
                "current_irrigation_plan_waiting_for_morning" if value.get("status") == "rootline_reassessment_not_due" else
                "current_irrigation_plan_unchanged" if value.get("status") in {
                    "rootline_reassessment_unchanged", "rootline_reassessment_replayed_noop"}
                else "current_irrigation_plan_delivery_unconfirmed")
            return {**value, "success": status == 200 and value.get("success") is True,
                "status": value.get("status") if status == 200 else "scheduled_reassessment_delivery_contained",
                "plan_delivery_status": delivery_status,
                "plan_reassessment_status": str(value.get("status") or ""),
                "plan_delivery_underlying_status": str(proof.get("status") or value.get("status") or ""),
                "scheduled_underlying_status": str(value.get("status") or ""),
                "plan_delivery_recorded": confirmed and recorded.get("success") is True,
                "daily_plan_created": receipt.get("created") is True,
                "daily_plan_id": str((receipt.get("daily_plan") or {}).get("daily_plan_id") or "")}

        transitions_reported = False
        def transition_reports(supervision):
            nonlocal transitions_reported
            if transitions_reported or (not production_persistence and equipment_notification_cycle is None):
                return supervision
            # One recovery turn, after control and before optional report scans.
            # Mark before invocation so failure cannot cause another attempt here.
            transitions_reported = True
            try:
                if equipment_notification_cycle is None:
                    from modules.oom_sakkie.rootline_transition_notifications import recover_transition_notifications
                    configured_owner = str(source.get("ROOTLINE_REASSESSMENT_OWNER_USER_ID") or "").strip()
                    if configured_owner and configured_owner != scheduled_owner:
                        outcome = {"success": False, "status": "notification_recipient_unproven",
                            "telegram_sends": 0, "notification_count": 0, "hardware_commands": 0}
                    else:
                        outcome = stage_timings.call("equipment_notifications", recover_transition_notifications,
                            notify=notify, now=scheduler_now,
                            owner_user_id=scheduled_owner, chat_id=scheduled_chat)
                else:
                    outcome = stage_timings.call("equipment_notifications", equipment_notification_cycle,
                        notify=notify, now=scheduler_now)
            except RootlineCycleDeadlineExceeded:
                outcome = {"success": False, "status": "rootline_transition_notifications_deferred",
                    "telegram_sends": 0}
            except Exception as exc:
                from modules.telemetry.rootline_failure_diagnostics import exception_failure
                outcome = {"success": False, "status": "rootline_transition_notifications_unavailable",
                    "failure": exception_failure(exc), "telegram_sends": 0}
            from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
            return {**supervision, "equipment_notification_status": str(outcome.get("status") or ""),
                "equipment_notification_failure": sanitize_failure(outcome.get("failure")),
                "telegram_sends": int(supervision.get("telegram_sends") or 0) + int(outcome.get("telegram_sends") or 0)}

        pending_controller_connectivity = []
        def defer_controller_connectivity(callback):
            if pending_controller_connectivity:
                raise ValueError("controller_connectivity_already_pending")
            pending_controller_connectivity.append(callback)

        def refresh_deferred_connectivity(supervision):
            if pending_controller_connectivity:
                # Consume before invocation: failure/cancellation cannot replay
                # this optional read, and nothing escapes this request scope.
                refresh_connectivity = pending_controller_connectivity.pop()
                with parent_optional_budget(), owned_deadline_checkpoint(
                        lambda **kw: parent_checkpoint(supervision, **kw)):
                    refresh_connectivity()

        provider_reported = False
        input_reported = False
        def equipment_reports(supervision, *, provider_only=False):
            nonlocal provider_reported, input_reported
            from modules.telemetry.rootline_input_health import input_health_enabled
            visibility_enabled = input_health_enabled(source)
            if not provider_only:
                refresh_deferred_connectivity(supervision)
            # Current controller outages precede optional incident scans. Those
            # scans must not consume the unchanged family-delivery reserve first.
            if production_persistence and not provider_only:
                try:
                    from modules.telemetry.rootline_controller_availability import notify_controller_availability
                    from modules.telemetry.rootline_irrigation_execution_store import rootline_irrigation_execution_store
                    # Reachability may have been recorded during this cycle.
                    # Judge its original clock at delivery time, not tick start.
                    controller_outcome = stage_timings.call("controller_notifications", notify_controller_availability,
                        notify=notify, store=rootline_irrigation_execution_store, now=parent_clock(),
                        database_url=source.get("DATABASE_URL"))
                except Exception as exc:
                    from modules.telemetry.rootline_failure_diagnostics import exception_failure
                    controller_outcome = {"success": False, "telegram_sends": 0,
                        "status": "controller_notifications_deferred", "failure": exception_failure(exc)}
                from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
                supervision = {**supervision,
                    "controller_notification_status": controller_outcome.get("status"),
                    "controller_notifications_confirmed": controller_outcome.get("success") is True,
                    "controller_notification_failure": sanitize_failure(controller_outcome.get("failure")),
                    "telegram_sends": int(supervision.get("telegram_sends") or 0)+int(controller_outcome.get("telegram_sends") or 0)}
            # Readback outages remain visible even when plan refresh fails.
            if visibility_enabled and not provider_reported and (production_persistence or provider_notification_cycle is not None):
                provider_reported = True
                try:
                    from modules.oom_sakkie.rootline_transition_notifications import recover_provider_notifications
                    provider_reporter = provider_notification_cycle or recover_provider_notifications
                    provider_outcome = stage_timings.call("provider_notifications", provider_reporter, notify=notify, now=scheduler_now, environ=source)
                except Exception as exc:
                    provider_outcome = {"success": False, "status": "rootline_provider_notifications_deferred",
                        "error_type": type(exc).__name__, "telegram_sends": 0}
                supervision = {**supervision,
                    "provider_notification_status": str(provider_outcome.get("status") or ""),
                    "provider_notifications_confirmed": provider_outcome.get("success") is True,
                    "telegram_sends": int(supervision.get("telegram_sends") or 0)
                        + int(provider_outcome.get("telegram_sends") or 0)}
            if visibility_enabled and not input_reported and (production_persistence or input_notification_cycle is not None):
                input_reported = True
                try:
                    from modules.oom_sakkie.rootline_transition_notifications import recover_input_notifications
                    input_reporter = input_notification_cycle or recover_input_notifications
                    input_outcome = stage_timings.call("input_notifications", input_reporter, notify=notify, now=scheduler_now, environ=source,
                        recipient={"owner_user_id": parsed["telegram_user_id"],
                            "chat_id": parsed["telegram_chat_id"], "language": scheduled_principal.language})
                except Exception as exc:
                    input_outcome = {"success": False, "status": "rootline_input_notifications_deferred",
                        "error_type": type(exc).__name__, "telegram_sends": 0}
                supervision = {**supervision,
                    "input_notification_status": str(input_outcome.get("status") or ""),
                    "input_notifications_confirmed": input_outcome.get("success") is True,
                    "telegram_sends": int(supervision.get("telegram_sends") or 0)
                        + int(input_outcome.get("telegram_sends") or 0)}
            if provider_only or (not production_persistence and equipment_notification_cycle is None):
                return supervision
            return transition_reports(supervision)

        report_progress = {"telegram_sends": 0, "telegram_edits": 0, "hardware_commands": 0}
        @stage_timings.stage("manager_reports")
        def invoke_reports(supervision):
            remaining_seconds()
            deliver = deliver_report
            if production_persistence:
                try:
                    from modules.oom_sakkie.bounded_postgres_read import connect_bounded_read
                    with connect_bounded_read(database_url=source.get("DATABASE_URL")) as connection:
                        with connection.cursor() as cursor:
                            cursor.execute("select 1")
                            cursor.fetchone()
                except Exception:
                    return {"success": False,
                        "status": "scheduled_reassessment_database_unavailable",
                        "telegram_sends": 0, "telegram_edits": 0, "hardware_commands": 0,
                        "writes_farm_data": False, "automatic_irrigation_authority": False,
                        "answer": ("The scheduled assessment could not load its durable context. "
                                   "Active irrigation supervision is reported separately.")}
            # Control has already advanced under this minute claim. Establish
            # and read back the date-stable reporting plan before any brief or
            # protected delivery; reporting failure cannot undo control effects.
            projected_current = None
            plan_projection = {"created": False, "daily_plan": {}}
            if production_persistence or daily_plan_generator is not None:
                try:
                    projected_current, plan_projection = ensure_daily_plan()
                except Exception as exc:
                    return {**daily_plan_failure(exc), "automatic_irrigation_authority": False}
            report_progress["writes_farm_data"] = plan_projection.get("created") is True
            remaining_seconds()
            plan_loader = ((lambda: projected_current)
                if projected_current is not None else scheduled_loader)
            try:
                from modules.oom_sakkie.documents_green_followup_runtime import (
                    recover_documents_green_physical_follow_up)
                documents_follow_up = recover_documents_green_physical_follow_up(
                    owner_user_id=str(manual_payload.get("owner_user_id") or ""),
                    chat_id=str(manual_payload.get("chat_id") or ""),
                    trigger_id=str(manual_payload.get("trigger_id") or ""),
                    now=scheduler_now, environ=source)
                if documents_follow_up.get("handled"):
                    documents_delivery = deliver({
                        "telegram_user_id": str(manual_payload.get("owner_user_id") or ""),
                        "telegram_chat_id": str(manual_payload.get("chat_id") or ""),
                        "provider_message_id": "scheduled:documents:" + str(
                            manual_payload.get("trigger_id") or ""),
                        "provider_timestamp": str(manual_payload.get("trigger_timestamp") or "")},
                        documents_follow_up, specialist="DOCUMENTS",
                        mission_id=str(documents_follow_up.get("mission_id") or ""),
                        card_mission_id=str(documents_follow_up.get("card_mission_id") or ""))
                    if documents_follow_up.get("callback_token"):
                        documents_delivery = _bind_protected_preview_card(
                            documents_follow_up, documents_delivery)
                    return {**documents_follow_up,
                        "success": documents_delivery.get("success") is True,
                        "delivery": documents_delivery,
                        "telegram_sends": int(documents_delivery.get("telegram_sends") or 0)}
            except Exception as exc:
                return {"success": False,
                    "status": "documents_physical_follow_up_recovery_pending",
                    "error_type": type(exc).__name__, "telegram_sends": 0,
                    "printer_calls": 0, "hardware_commands": 0,
                    "writes_farm_data": False, "recovery_required": True}
            remaining_seconds()
            presence_recovery = recover_pending_protected_delivery()
            if presence_recovery.get("status") not in {"no_reassessable_mixer_presence",
                    "protected_delivery_terminal_noop",
                    "protected_delivery_recovery_unavailable"}:
                return presence_recovery
            mixer_recovery = {"status": "fertilizer_recovery_unproven",
                              "hardware_commands": 0, "telegram_sends": 0}
            try:
                from modules.oom_sakkie.farm_manager_runtime import (
                    _load_herdmaster, _load_rootline, HERD_EVIDENCE_BUDGET_SECONDS)
                from modules.pig_weights.farm_supabase_read_service import get_breeding_attention_source_snapshot
                from modules.sales.sales_transaction_read import list_sales_transactions
                manager_now = scheduler_now or datetime.now(timezone.utc)
                manager_owner = str(manual_payload.get("owner_user_id") or "")
                authority = issue_gateway_owner_authority(manager_owner,
                    str(manual_payload.get("chat_id") or ""))
                from contextvars import copy_context
                remaining_seconds()
                executor = ThreadPoolExecutor(max_workers=4,
                    thread_name_prefix="oom-daily-manager")
                try:
                    from modules.pig_weights.mating_routes import (
                        _bounded_read_connection, require_complete_breeding_snapshot)
                    # One complete per-invocation breeding read supplies both
                    # canonical HERDMASTER projection and the litter watch.
                    # Its lifetime cannot exceed the existing herd wait budget.
                    with cycle_budget(time.monotonic() + HERD_EVIDENCE_BUDGET_SECONDS):
                        breeding = executor.submit(copy_context().run,
                            get_breeding_attention_source_snapshot,
                            connect_factory=_bounded_read_connection,
                            deadline_seconds=remaining_seconds(20))
                        def breeding_snapshot():
                            remaining_seconds()
                            return require_complete_breeding_snapshot(breeding.result(
                                timeout=remaining_seconds(HERD_EVIDENCE_BUDGET_SECONDS)))
                        futures = {"litters": breeding,
                            "herd": executor.submit(copy_context().run, _load_herdmaster, authority,
                                manager_owner, manager_now,
                                str(manual_payload.get("language") or "en"), breeding_snapshot)}
                    futures["sales"] = executor.submit(copy_context().run, list_sales_transactions)
                    from modules.oom_sakkie.bounded_postgres_read import OWNER_REQUEST_DEADLINE_SECONDS
                    done, pending = wait(tuple(futures.values()),
                                         timeout=remaining_seconds(OWNER_REQUEST_DEADLINE_SECONDS))
                    if futures["herd"] not in done:
                        raise TimeoutError("daily_manager_specialist_deadline")
                    specialists = [futures["herd"].result(),
                        projected_current if projected_current is not None else
                        _load_rootline(manager_now, str(manual_payload.get("language") or "en"))]
                    litter_rows = []
                    if futures["litters"] in done:
                        snapshot = require_complete_breeding_snapshot(futures["litters"].result())
                        litter_rows = snapshot["allocation_inputs"]["litter_rows"]
                    else:
                        raise TimeoutError("daily_manager_breeding_snapshot_deadline")
                    sale_rows = []
                    if futures["sales"] in done:
                        try:
                            sales_payload, sales_status = futures["sales"].result()
                            if sales_status == 200 and sales_payload.get("success") is True:
                                sale_rows = sales_payload.get("sales_transactions") or []
                        except Exception:
                            sale_rows = []
                    for future in pending:
                        future.cancel()
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)
                remaining_seconds()
                daily = run_daily_farm_manager(owner_user_id=manager_owner,
                    chat_id=str(manual_payload.get("chat_id") or ""),
                    specialist_results=specialists, litter_rows=litter_rows,
                    sale_rows=sale_rows,
                    deliver=deliver, now=manager_now,
                    language=str(manual_payload.get("language") or "en"))
            except TimeoutError:
                daily = {"success": False, "status": "daily_farm_manager_deadline_exceeded",
                         "telegram_sends": 0, "telegram_edits": 0,
                         "hardware_commands": 0, "writes_farm_data": False}
            except Exception as exc:
                from modules.oom_sakkie.bounded_postgres_read import is_database_unavailable
                daily = {"success": False, "status": (
                    "daily_farm_manager_database_unavailable"
                    if production_persistence and is_database_unavailable(exc)
                    else "daily_farm_manager_unavailable"),
                         "telegram_sends": 0, "telegram_edits": 0,
                         "hardware_commands": 0, "writes_farm_data": False}
            report_progress["telegram_sends"] += int(daily.get("telegram_sends") or 0)
            report_progress["telegram_edits"] += int(daily.get("telegram_edits") or 0)
            if daily.get("writes_farm_data") is True:
                report_progress["writes_farm_data"] = True
            if daily.get("status") in {"daily_farm_manager_deadline_exceeded",
                                      "daily_farm_manager_database_unavailable",
                                      "daily_farm_manager_unavailable"}:
                database_unavailable = daily.get("status") == "daily_farm_manager_database_unavailable"
                evidence_unavailable = daily.get("status") == "daily_farm_manager_unavailable"
                return {"success": False,
                    "status": ("scheduled_reassessment_database_unavailable" if database_unavailable
                               else "scheduled_reassessment_evidence_unavailable" if evidence_unavailable
                               else "scheduled_reassessment_evidence_deadline_exceeded"),
                    "daily_presentation_status": str(daily.get("status") or "unavailable"),
                    "telegram_sends": int(mixer_recovery.get("telegram_sends") or 0),
                    "telegram_edits": 0,
                    "hardware_commands": int(mixer_recovery.get("hardware_commands") or 0),
                    "writes_farm_data": False, "automatic_irrigation_authority": False,
                    "answer": (("The scheduled assessment lost durable database availability. "
                                "No further ROOTLINE assessment was started; the durable schedule "
                                "remains recoverable.") if database_unavailable else
                               ("The scheduled manager evidence was unavailable. "
                                "Active irrigation supervision is reported separately; "
                                "the durable schedule remains recoverable.") if evidence_unavailable else
                               ("The scheduled assessment exceeded its bounded evidence deadline. "
                                "No further ROOTLINE assessment was started; the durable schedule "
                                "remains recoverable."))}
            remaining_seconds()
            if not str(source.get("DATABASE_URL") or "").strip():
                mixer_recovery = {"status": "no_active_fertilizer_commissioning",
                    "hardware_commands": 0, "telegram_sends": 0}
            else:
                try:
                    from modules.oom_sakkie.rootline_fertilizer_commissioning_runtime import (
                        MISSION_ID, recover_fertilizer_commissioning,
                    )
                    mixer_recovery = recover_fertilizer_commissioning(
                        now=scheduler_now, environ=source)
                    if mixer_recovery.get("answer"):
                        mixer_parsed = {
                            "telegram_user_id": str(manual_payload.get("owner_user_id") or ""),
                            "telegram_chat_id": str(manual_payload.get("chat_id") or ""),
                            "provider_message_id": "scheduled:fertilizer:" + str(
                                manual_payload.get("trigger_id") or ""),
                            "provider_timestamp": str(manual_payload.get("trigger_timestamp") or "")}
                        mixer_delivery = deliver(mixer_parsed, mixer_recovery,
                            specialist="ROOTLINE", mission_id=MISSION_ID,
                            card_mission_id=MISSION_ID)
                        mixer_recovery = {**mixer_recovery,
                            "telegram_sends": int(mixer_delivery.get("telegram_sends") or 0)}
                except Exception:
                    mixer_recovery = {"status": "fertilizer_recovery_unproven",
                        "hardware_commands": 0, "telegram_sends": 0}
            report_progress["hardware_commands"] += int(mixer_recovery.get("hardware_commands") or 0)
            report_progress["telegram_sends"] += int(mixer_recovery.get("telegram_sends") or 0)
            remaining_seconds()
            mixer_status = str(mixer_recovery.get("status") or "")
            mixer_owns_controller = mixer_status not in {
                "no_active_fertilizer_commissioning", "auxiliary_completed"}
            # The current plan already ran before unrelated manager reporting.
            plan_result = {**current_plan_result, "telegram_sends": 0, "telegram_edits": 0}
            plan_reassessment_status = str(plan_result.get("status") or "")
            plan_delivery_confirmed = plan_result.get("success") is True
            plan_delivery_status = str(plan_result.get("plan_delivery_status") or "current_irrigation_plan_delivery_unconfirmed")
            # Control already advanced under this minute claim, before reporting.
            if mixer_owns_controller:
                return {**plan_result,
                    "success": plan_delivery_confirmed,
                    "status": ("scheduled_rootline_plan_delivered_execution_contained"
                        if plan_delivery_confirmed else "scheduled_rootline_plan_delivery_contained"),
                    "plan_delivery_status": plan_delivery_status,
                    "plan_reassessment_status": plan_reassessment_status,
                    "execution_status": mixer_status,
                    "hardware_commands": int(mixer_recovery.get("hardware_commands") or 0),
                    "writes_farm_data": plan_projection.get("created") is True,
                    "daily_plan_created": plan_projection.get("created") is True,
                    "daily_presentation_status": str(daily.get("status") or ""),
                    "daily_presentation_identity": str(daily.get("daily_identity") or ""),
                    "daily_plan_id": str((plan_projection.get("daily_plan") or {}).get(
                        "daily_plan_id") or ""),
                    "telegram_sends": int(daily.get("telegram_sends") or 0)
                        + int(mixer_recovery.get("telegram_sends") or 0)
                        + int(plan_result.get("telegram_sends") or 0)}
            if not plan_delivery_confirmed:
                return {**plan_result, "success": False,
                        "scheduled_underlying_status": plan_reassessment_status,
                        "status": "scheduled_reassessment_delivery_contained",
                        "plan_delivery_status": plan_delivery_status,
                        "plan_reassessment_status": plan_reassessment_status,
                        "execution_status": "not_attempted",
                        "writes_farm_data": plan_projection.get("created") is True,
                        "daily_plan_created": plan_projection.get("created") is True,
                        "daily_plan_id": str((plan_projection.get("daily_plan") or {}).get(
                            "daily_plan_id") or "")}
            return {**plan_result, "daily_presentation_status": str(daily.get("status") or ""),
                    "daily_presentation_identity": str(daily.get("daily_identity") or ""),
                    "writes_farm_data": plan_projection.get("created") is True,
                    "daily_plan_created": plan_projection.get("created") is True,
                    "daily_plan_id": str((plan_projection.get("daily_plan") or {}).get(
                        "daily_plan_id") or ""),
                    "telegram_sends": int(daily.get("telegram_sends") or 0)
                        + int(plan_result.get("telegram_sends") or 0),
                    "plan_delivery_status": plan_delivery_status,
                    "plan_reassessment_status": plan_reassessment_status,
                    "execution_status": "not_enabled"}
        @stage_timings.stage("supervision")
        def supervise(*, defer_new_work=False, report_recovery=False):
            # Only a newly claimed authenticated minute reaches this path.
            # Replay recovery above remains delivery-only.
            short_result = {}
            short_supervisor = short_auxiliary_supervision_cycle
            if short_supervisor is None and production_persistence and managed_device_cycle is None:
                from modules.telemetry.rootline_execution_runtime import supervise_rootline_owned_injector
                short_supervisor = supervise_rootline_owned_injector
            if short_supervisor is not None:
                try:
                    with mandatory_safety():
                        short_result = dict(stage_timings.call("short_auxiliary_supervision", short_supervisor, environ=source) or {})
                    if not short_result:
                        raise ValueError("injector_priority_result_missing")
                except Exception as exc:
                    short_result = {"success": False, "status": "injector_priority_supervision_unproven",
                        "hardware_commands": 0, "effects_unknown": True, "error_type": type(exc).__name__}
            defer_optional = (defer_new_work or short_result.get("short_auxiliary_handled") is True
                or short_result.get("success") is False)
            supervisor = active_supervision_cycle
            if supervisor is None:
                from modules.telemetry.rootline_execution_runtime import supervise_rootline_active_execution
                supervisor = supervise_rootline_active_execution
            with mandatory_safety():
                supervision = dict(stage_timings.call("active_supervision", supervisor, notify=notify, environ=source, now=scheduler_now,
                    owner_user_id=scheduled_owner, chat_id=scheduled_chat) or {})
            supervision["active_supervision_status"] = str(supervision.get("status") or "unknown")
            if supervision.get("active_supervision_status") in {"active_segment_owned", "irrigation_command_duty_active"}:
                active = supervision.get("execution")
                if isinstance(active, dict) and active.get("execution_id"):
                    parent_deadline_probe["execution"] = dict(active)
                    from modules.telemetry.rootline_cycle_budget import on_deadline
                    parent_deadline_probe["original_bound"] = on_deadline()
                    from time import monotonic
                    from modules.telemetry.rootline_command_acceptance import command_stop_deadline
                    stop = command_stop_deadline(active)
                    if stop is not None:
                        parent_deadline_probe["monotonic_stop"] = monotonic()+max(0.0,(stop-parent_clock()).total_seconds())

            if short_result:
                supervision["short_auxiliary_result"] = short_result
                supervision["short_auxiliary_optional_deferred"] = defer_optional
                supervision["hardware_commands"] = int(supervision.get("hardware_commands") or 0) + int(short_result.get("hardware_commands") or 0)
                if short_result.get("writes_farm_data") is True:
                    supervision["writes_farm_data"] = True
                if short_result.get("effects_unknown") is True:
                    supervision["effects_unknown"] = True
                if short_result.get("success") is not True:
                    supervision["success"] = False
            irrigation_safe = (supervision.get("success") is True
                and supervision.get("active_execution_found") in (True, False))
            if not irrigation_safe:
                supervision.update(success=False,
                    execution_status=str(supervision.get("status") or "unknown"),
                    status="scheduled_rootline_active_supervision_unproven")
            idle_report_recovery = (report_recovery is True and irrigation_safe
                and supervision.get("active_execution_found") is False
                and short_result.get("success") is True
                and short_result.get("status") == "no_owned_short_injector"
                and short_result.get("auxiliary_inventory_empty") is True)
            # Deliberate idle admission deferral is not a short-duty failure.
            # Active camps/auxiliaries retain ordinary admission and pulses.
            if report_recovery:
                supervision["idle_report_recovery_eligible"] = idle_report_recovery
            defer_admission = defer_optional or idle_report_recovery
            admission_checked = False
            def admit_irrigation(managed_result):
                nonlocal admission_checked
                if admission_checked:
                    return
                admission_checked = True
                if (not parent_deadline_probe.get("execution") and not defer_admission and irrigation_safe and managed_result.get("blocks_bc") is not True
                        and any(str(source.get(flag) or "").lower() == "true"
                                for flag in ("ROOTLINE_AUTONOMOUS_BC_ENABLED", "ROOTLINE_A_ENABLED", "ROOTLINE_E_ENABLED"))
                        and supervision.get("active_supervision_status") in {
                            "no_active_irrigation", "segment_completed", "segment_stopped_outcome_unconfirmed", "irrigation_off_command_accepted"}):
                    cycle = execution_cycle
                    if cycle is None:
                        from modules.telemetry.rootline_execution_runtime import run_rootline_execution_cycle
                        cycle = run_rootline_execution_cycle
                    try:
                        control = dict(stage_timings.call("irrigation_admission", cycle, notify=notify, environ=source, now=scheduler_now,
                            owner_user_id=scheduled_owner, chat_id=scheduled_chat,
                            next_reassessment_at=str(payload.get("next_due_at") or payload.get("due_at") or ""),
                            observation_store=state_store) or {})
                        if not control:
                            raise ValueError("irrigation_control_result_missing")
                    except Exception as exc:
                        from modules.telemetry.rootline_failure_diagnostics import exception_failure
                        control = {"success": False, "status": "irrigation_control_unproven",
                            "error_type": type(exc).__name__, "effects_unknown": True}
                        supervision["irrigation_failure"] = exception_failure(exc)
                    if control.get("irrigation_failure"):
                        from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
                        failure = sanitize_failure(control["irrigation_failure"])
                        if failure:
                            supervision["irrigation_failure"] = failure
                    supervision["irrigation_admission_status"] = str(control.get("status") or "unknown")
                    supervision["execution_status"] = (str(supervision.get("active_supervision_status"))
                        if supervision.get("active_execution_found") is True and not control.get("hardware_commands")
                        else supervision["irrigation_admission_status"])
                    supervision["control_result"] = control
                    from modules.telemetry.rootline_failure_diagnostics import sanitize_no_send
                    supervision.update(sanitize_no_send(control))
                    for field in ("hardware_commands", "telegram_sends", "telegram_edits"):
                        value = control.get(field) or (control.get("telegram_messages") if field == "telegram_sends" else 0)
                        supervision[field] = int(supervision.get(field) or 0) + int(value or 0)
                    if control.get("writes_farm_data") is True:
                        supervision["writes_farm_data"] = True
                    elif "writes_farm_data" in control and control["writes_farm_data"] is None:
                        supervision["writes_farm_data"] = None
                    if control.get("effects_unknown") is True:
                        supervision["effects_unknown"] = True
                    if control.get("success") is not True:
                        supervision["success"] = False
                    # Only a proven inert admission may omit the middle pass.
                    # Owned deadlines/inventory and post-planning safety remain
                    # the managed runtime's independent mandatory obligations.
                    return not (control.get("success") is True
                        and control.get("status") == "planner_hold_or_no_dispatchable_zone"
                        and type(control.get("hardware_commands")) is int
                        and control["hardware_commands"] == 0
                        and control.get("writes_farm_data") is False
                        and control.get("effects_unknown") is not True)
            managed_enabled = any(str(source.get(flag) or "").lower() == "true" for flag in (
                "ROOTLINE_FERTILIZER_MIXING_ENABLED",
                "ROOTLINE_FERTILIZER_INJECTION_ENABLED", "ROOTLINE_BOREHOLE_ENABLED",
                "ROOTLINE_ESKOM_ENABLED"))
            managed_result = {}
            if production_persistence or managed_device_cycle is not None or managed_enabled:
                managed = managed_device_cycle
                if managed is None:
                    from modules.telemetry.rootline_execution_runtime import run_rootline_managed_device_reassessment
                    from functools import partial
                    managed = partial(run_rootline_managed_device_reassessment, stage_timings=stage_timings,
                        defer_controller_connectivity=defer_controller_connectivity, allow_eskom_off=managed_enabled)
                try:
                    # A short-duty pass may already have spent most of this
                    # minute. Keep owned auxiliary/borehole/grid recovery, but
                    # leave new starts and planning to the next durable tick.
                    with parent_optional_budget(), owned_deadline_checkpoint(
                            lambda **kw: parent_checkpoint(supervision, **kw)), (
                            mandatory_safety() if defer_optional else nullcontext()):
                        managed_result = dict(stage_timings.call("managed_control", managed, environ=source, now=scheduler_now,
                            after_safety=None if defer_admission else admit_irrigation,
                            # Active ownership makes admission inert. Keep callback
                            # sequencing for deferred proof, without a redundant pass.
                            refresh_after_safety=supervision["active_supervision_status"] not in {"active_segment_owned", "irrigation_command_duty_active"},
                            allow_borehole_starts=not defer_admission and str(source.get("ROOTLINE_BOREHOLE_ENABLED") or "").lower() == "true",
                            allow_new_starts=not defer_admission and managed_enabled and irrigation_safe and supervision.get("status") in {
                                "no_active_irrigation", "active_segment_owned", "segment_completed",
                                "irrigation_command_duty_active", "irrigation_off_command_accepted",
                                "segment_stopped_outcome_unconfirmed"}) or {})
                    if not managed_result:
                        raise ValueError("managed_supervision_result_missing")
                except Exception as exc:
                    from modules.telemetry.rootline_failure_diagnostics import exception_failure
                    try:
                        managed_failure = exception_failure(exc)
                    except Exception:
                        managed_failure = {}
                    managed_result = {"success": False, "status": "managed_supervision_unproven",
                        "error_type": type(exc).__name__, "hardware_commands": 0,
                        "effects_unknown": True, "blocks_bc": True,
                        "current_failure": managed_failure}
                supervision["managed_device_result"] = managed_result
                if managed_result.get("short_auxiliary_duty_owned") is True:
                    supervision["short_auxiliary_duty_owned"] = True
                    supervision["short_auxiliary_stop_deadline"] = managed_result.get("short_auxiliary_stop_deadline")
                supervision["managed_device_status"] = str(managed_result.get("status") or "unknown")
                supervision["auxiliary_inventory_retry_required"] = managed_result.get("auxiliary_inventory_retry_required") is True
                from modules.telemetry.rootline_failure_diagnostics import sanitize_auxiliary_rejections
                supervision["auxiliary_admission_rejections"] = sanitize_auxiliary_rejections(
                    managed_result.get("auxiliary_admission_rejections"))
                supervision["hardware_commands"] = int(supervision.get("hardware_commands") or 0) + int(
                    managed_result.get("hardware_commands") or 0)
                if managed_result.get("writes_farm_data") is True or managed_result.get("hardware_commands"):
                    supervision["writes_farm_data"] = True
                if managed_result.get("effects_unknown") is True:
                    supervision["effects_unknown"] = True
                if managed_result.get("success") is not True:
                    supervision["success"] = False
            if not defer_new_work and not admission_checked:
                admit_irrigation(managed_result)
            if "execution_status" not in supervision and managed_result.get("managed_device_recovery") is True:
                supervision["execution_status"] = str(managed_result.get("status") or "")
            parent_checkpoint(supervision, safety_complete=(managed_result.get("success") is True
                and managed_result.get("effects_unknown") is not True and managed_result.get("blocks_bc") is not True))
            return supervision

        parent_deadline_probe = {}
        parent_clock = supervision_clock or (lambda: datetime.now(timezone.utc))
        from modules.telemetry.rootline_owned_deadlines import owned_deadline_checkpoint, wait_for_parent_deadline
        from contextlib import contextmanager
        @contextmanager
        def parent_optional_budget():
            from time import monotonic
            from modules.telemetry.rootline_command_acceptance import command_stop_deadline
            from modules.telemetry.rootline_cycle_budget import cycle_budget
            execution = parent_deadline_probe.get("execution")
            deadline = command_stop_deadline(execution) if execution else None
            if deadline is None:
                yield
                return
            current = parent_clock()
            cap = min(parent_deadline_probe.get("monotonic_stop", float("inf")),
                monotonic()+max(0.0,(deadline-current).total_seconds()))
            with cycle_budget(cap):
                yield

        def parent_checkpoint(supervision, *, safety_complete=False):
            execution = parent_deadline_probe.get("execution")
            if (safety_complete and execution and not parent_deadline_probe.get("checked")
                    and not parent_deadline_probe.get("wait_abandoned")):
                from time import sleep
                from modules.telemetry.rootline_irrigation_execution_store import rootline_irrigation_execution_store
                with mandatory_safety():
                    wait_result = wait_for_parent_deadline(execution,
                        store=parent_deadline_store or rootline_irrigation_execution_store,
                        clock=parent_clock, wait=parent_deadline_wait or sleep,
                        original_bound=parent_deadline_probe.get("original_bound"))
                if wait_result not in {"parent_due", "earlier_owned_deadline"}:
                    parent_deadline_probe["wait_abandoned"] = True
            supervision.update(recheck_due_parent(supervision))
            if execution and not parent_deadline_probe.get("checked") and not parent_deadline_probe.get("wait_abandoned"):
                return {"execution": execution, "original_bound": parent_deadline_probe.get("original_bound")}


        @stage_timings.stage("parent_recheck")
        def recheck_due_parent(supervision):
            execution = parent_deadline_probe.get("execution") or {}
            if not execution or parent_deadline_probe.get("checked"):
                return supervision
            from modules.telemetry.rootline_command_acceptance import command_stop_deadline
            try:
                deadline = command_stop_deadline(execution)
                if deadline is None:
                    raw = execution.get("primary_stop_deadline")
                    deadline = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                current = parent_clock()
                if deadline.tzinfo is None or current < deadline:
                    return supervision
            except (TypeError, ValueError):
                return supervision
            parent_deadline_probe["checked"] = True
            supervisor = active_supervision_cycle
            if supervisor is None:
                from modules.telemetry.rootline_execution_runtime import supervise_rootline_active_execution
                supervisor = supervise_rootline_active_execution
            try:
                with mandatory_safety():
                    fresh = dict(supervisor(notify=notify, environ=source, now=current,
                        owner_user_id=scheduled_owner, chat_id=scheduled_chat) or {})
                if not fresh:
                    raise ValueError("active_supervision_result_missing")
            except Exception as exc:
                from modules.telemetry.rootline_failure_diagnostics import exception_failure
                fresh = {"success": False, "status": "active_irrigation_supervision_unproven",
                    "effects_unknown": True, "irrigation_failure": exception_failure(exc)}
            combined = dict(supervision)
            for field in ("hardware_commands", "telegram_sends", "telegram_edits"):
                combined[field] = int(supervision.get(field) or 0) + int(fresh.get(field) or 0)
            for field in ("effects_unknown", "provider_effects_unknown", "active_supervision_write_attempted"):
                combined[field] = supervision.get(field) is True or fresh.get(field) is True
            if fresh.get("writes_farm_data") is True:
                combined["writes_farm_data"] = True
            elif "writes_farm_data" in fresh and fresh["writes_farm_data"] is None and combined.get("writes_farm_data") is not True:
                combined["writes_farm_data"] = None
            combined["success"] = supervision.get("success") is True and fresh.get("success") is True
            combined["active_supervision_status"] = str(fresh.get("status") or "unknown")
            combined["execution_status"] = combined["active_supervision_status"]
            combined["status"] = combined["active_supervision_status"]
            for field in ("execution", "active_execution_found", "irrigation_failure"):
                if field in fresh:
                    combined[field] = fresh[field]
            return combined

        @stage_timings.stage("daily_program")
        def ensure_due_program_after_safety():
            if not production_persistence:
                return {}
            try:
                remaining_seconds()
                from modules.telemetry.rootline_water_energy_plan import ensure_due_daily_program
                program, code = ensure_due_daily_program(
                    database_url=str(source.get("DATABASE_URL") or "") or None,
                    now=scheduler_now or datetime.now(timezone.utc))
                return {"daily_program_status": program.get("status"),
                    "daily_program_ready": code < 400 and program.get("success") is True}
            except Exception as exc:
                return {"daily_program_status": "planning_unavailable_safety_preserved",
                    "daily_program_ready": False, "daily_program_error_type": type(exc).__name__}

        def invoke_owned_duties():
            # Report cadence is unknown. Keep only existing owned shutdown and
            # recovery, without planning, admissions, new starts or report scans.
            supervision = supervise(defer_new_work=True)
            return {**supervision,
                "status": ("scheduled_rootline_owned_duties_supervised" if supervision.get("success") is True
                    else "scheduled_rootline_owned_duties_unproven"),
                "report_work_due": False, "report_effects_unknown": False,
                "plan_delivery_status": "report_cadence_unavailable_deferred",
                "next_action_owner": "ROOTLINE", "next_trigger": "next_authenticated_minute"}

        def inventory_retry(supervision, *, report_due):
            if (supervision.get("active_execution_found") is True
                    and supervision.get("auxiliary_inventory_retry_required") is True):
                # Mandatory parent/auxiliary/OFF checks have completed. A failed
                # inventory cannot admit a pulse; optional recovery scans must
                # not occupy the next minute of its finite eligible window.
                return {**supervision, "success": False,
                    "status": "scheduled_rootline_inventory_retry_required",
                    "report_work_due": report_due, "report_effects_unknown": False,
                    "plan_delivery_status": "inventory_retry_reporting_deferred",
                    "next_action_owner": "ROOTLINE", "next_trigger": "next_authenticated_minute"}
            return None

        def short_duty_transition_reports(supervision):
            # Report current canonical edges only when the entire existing work
            # allowance fits before the owned stop. Never spend its OFF reserve.
            from modules.telemetry.rootline_command_acceptance import command_stop_deadline
            from modules.telemetry.rootline_cycle_budget import REPORT_MINIMUM_SECONDS
            try:
                raw = supervision.get("short_auxiliary_stop_deadline")
                execution = (supervision.get("short_auxiliary_result") or {}).get("execution")
                deadline = (datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                    if raw else command_stop_deadline(execution) if isinstance(execution, dict) else None)
                if deadline is None or deadline.tzinfo is None:
                    return supervision
                allowance = remaining_seconds(minimum=REPORT_MINIMUM_SECONDS)
                if (deadline-parent_clock()).total_seconds() <= allowance:
                    return supervision
                with parent_optional_budget():
                    return transition_reports(supervision)
            except RootlineCycleDeadlineExceeded:
                return supervision
            except (ValueError, TypeError, AttributeError):
                return supervision

        def invoke_safety_only():
            supervision = supervise()
            if supervision.get("short_auxiliary_duty_owned") is True:
                supervision = short_duty_transition_reports(supervision)
                return {**supervision, "status": "scheduled_rootline_short_duty_owned",
                    "report_work_due": False, "next_action_owner": "ROOTLINE",
                    "next_trigger": "next_authenticated_minute"}
            if supervision.get("short_auxiliary_optional_deferred") is True:
                supervision = short_duty_transition_reports(supervision)
                return {**supervision, "status": "scheduled_rootline_short_duty_supervised",
                    "report_work_due": False, "plan_delivery_status": "short_duty_reporting_deferred",
                    "report_effects_unknown": False, "next_action_owner": "ROOTLINE",
                    "next_trigger": "next_authenticated_minute"}
            retry = inventory_retry(supervision, report_due=False)
            if retry is not None:
                return retry
            try:
                with parent_optional_budget():
                    supervision = transition_reports(supervision)
            finally:
                supervision = recheck_due_parent(supervision)
            try:
                with parent_optional_budget():
                    supervision.update(ensure_due_program_after_safety())
            finally:
                supervision = recheck_due_parent(supervision)
            try:
                with parent_optional_budget():
                    supervision = equipment_reports(supervision)
            finally:
                supervision = recheck_due_parent(supervision)
            return {**supervision,
                "status": ("scheduled_rootline_active_supervised" if supervision.get("success") is True
                    else "scheduled_rootline_active_supervision_unproven"),
                "execution_status": str(supervision.get("execution_status") or supervision.get("status") or ""),
                "active_supervision_status": str(supervision.get("active_supervision_status") or supervision.get("status") or ""),
                "report_work_due": False}

        def invoke(*, report_recovery=False):
            nonlocal current_plan_result
            supervision = supervise(report_recovery=report_recovery)
            if supervision.get("short_auxiliary_duty_owned") is True:
                supervision = short_duty_transition_reports(supervision)
                return {**supervision, "status": "scheduled_rootline_short_duty_owned",
                    "report_work_due": True, "plan_delivery_status": "owned_short_duty_reporting_deferred",
                    "report_effects_unknown": False, "next_action_owner": "ROOTLINE",
                    "next_trigger": "next_authenticated_minute"}
            if supervision.get("short_auxiliary_optional_deferred") is True:
                supervision = short_duty_transition_reports(supervision)
                return {**supervision, "status": "scheduled_rootline_short_duty_supervised",
                    "report_work_due": True, "plan_delivery_status": "short_duty_reporting_deferred",
                    "report_effects_unknown": False, "next_action_owner": "ROOTLINE",
                    "next_trigger": "next_authenticated_minute"}
            retry = inventory_retry(supervision, report_due=True)
            if retry is not None:
                return retry
            try:
                with parent_optional_budget():
                    supervision.update(ensure_due_program_after_safety())
            finally:
                supervision = recheck_due_parent(supervision)
            # Prepare within the existing evidence allowance. Transition delivery
            # still precedes plan delivery and broader scans; later consumers
            # reuse this exact receipt or the original cached failure.
            if production_persistence or daily_plan_generator is not None:
                try:
                    with parent_optional_budget():
                        try:
                            ensure_daily_plan()
                        except Exception:
                            # Preserve failure reporting without skipping notices.
                            pass
                finally:
                    supervision = recheck_due_parent(supervision)
            try:
                with parent_optional_budget():
                    supervision = transition_reports(supervision)
            finally:
                supervision = recheck_due_parent(supervision)
            try:
                remaining_seconds(minimum=PROVIDER_DELIVERY_RESERVE_SECONDS)
            except RootlineCycleDeadlineExceeded:
                try:
                    refresh_deferred_connectivity(supervision)
                finally:
                    supervision = recheck_due_parent(supervision)
                return {**supervision, "success": False,
                    "status": "scheduled_rootline_reporting_deadline_deferred",
                    "report_effects_unknown": False, "report_work_due": True,
                    "next_action_owner": "ROOTLINE", "next_trigger": "next_authenticated_minute"}
            try:
                # Mandatory control already ran. Deliver the fresh current plan
                # before optional incident scans consume its provider reserve.
                # Scans still run on this pass (also when the plan is unchanged)
                # and retain their existing durable pending/deduplication rail.
                with parent_optional_budget():
                    current_plan_result = current_plan_report(supervision)
                    supervision = equipment_reports(supervision)
                    if supervision.get("success") is True and current_plan_result.get("success") is True:
                        result = dict(invoke_reports(supervision) or {})
                    else:
                        result = {**current_plan_result, "success": False, "telegram_sends": 0, "telegram_edits": 0}
                        if supervision.get("success") is not True:
                            result["status"] = str(supervision.get("status") or "scheduled_rootline_active_supervision_unproven")
                    for field in ("telegram_sends", "telegram_edits"):
                        result[field] = int(result.get(field) or 0) + int(current_plan_result.get(field) or 0)
                    result["success"] = result.get("success") is True and current_plan_result.get("success") is True
            except Exception as exc:
                result = {**report_progress, "success": False,
                    "telegram_sends": int(report_progress.get("telegram_sends") or 0) + int(current_plan_result.get("telegram_sends") or 0),
                    "plan_delivery_status": current_plan_result.get("plan_delivery_status", "current_irrigation_plan_delivery_unconfirmed"),
                    "status": "scheduled_rootline_reporting_unproven",
                    "error_type": type(exc).__name__, "writes_farm_data": None,
                    "write_state": "unknown", "report_effects_unknown": True}
            supervision = recheck_due_parent(supervision)
            result["success"] = result.get("success") is True and supervision.get("success") is True
            for field in ("plan_delivery_status", "plan_reassessment_status", "plan_delivery_recorded", "plan_delivery_underlying_status"):
                if field in current_plan_result:
                    result[field] = current_plan_result[field]
            # Reporting must not erase the exact control failure or its evidence.
            for key, value in supervision.items():
                if key not in {"hardware_commands", "telegram_sends", "telegram_edits", "writes_farm_data"}:
                    result.setdefault(key, value)
            result["active_supervision_status"] = str(supervision.get("active_supervision_status") or "")
            result["execution_status"] = str(supervision.get("execution_status") or supervision.get("status") or "")
            result["managed_device_status"] = str(supervision.get("managed_device_status") or "")
            result["managed_device_result"] = supervision.get("managed_device_result") or {}
            from modules.telemetry.rootline_failure_diagnostics import sanitize_auxiliary_rejections
            result["auxiliary_admission_rejections"] = sanitize_auxiliary_rejections(
                supervision.get("auxiliary_admission_rejections"))
            result["effects_unknown"] = (result.get("effects_unknown") is True
                or supervision.get("effects_unknown") is True)
            if "irrigation_admission_status" in supervision:
                result["irrigation_admission_status"] = supervision["irrigation_admission_status"]
            for field in ("hardware_commands", "telegram_sends", "telegram_edits"):
                result[field] = int(result.get(field) or 0) + int(supervision.get(field) or 0)
            if supervision.get("writes_farm_data") is True:
                result["writes_farm_data"] = True
            elif "writes_farm_data" in supervision and supervision["writes_farm_data"] is None:
                result["writes_farm_data"] = None
            result["equipment_notification_status"] = supervision.get("equipment_notification_status", "")
            from modules.telemetry.rootline_failure_diagnostics import sanitize_failure
            result["equipment_notification_failure"] = sanitize_failure(supervision.get("equipment_notification_failure"))
            result["controller_notification_status"] = supervision.get("controller_notification_status", "")
            result["controller_notifications_confirmed"] = supervision.get("controller_notifications_confirmed") is True
            result["controller_notification_failure"] = sanitize_failure(supervision.get("controller_notification_failure"))
            result["active_supervision_write_attempted"] = supervision.get("active_supervision_write_attempted") is True
            return result

        def bounded_schedule_store(action, identity, value):
            if action == "record_outcome":
                try:
                    value = {**value, "stage_timings": stage_timings.snapshot()}
                except Exception:
                    pass  # Observability must not prevent the existing outcome write.
                # Always try to retain the precise partial result and next owner.
                with mandatory_safety():
                    return schedule_store(action, identity, value)
            return schedule_store(action, identity, value)
        with cycle_budget(cycle_deadline):
            scheduled = run_due_reassessment(payload=payload, invoke=invoke, store=bounded_schedule_store,
                now=scheduler_now, invoke_not_due=invoke_safety_only,
                invoke_owned_duties=invoke_owned_duties,
                invoke_report_recovery=(lambda: invoke(report_recovery=True)) if production_persistence else None,
                recover_delivery=(recover_delivery_after_plan
                    if production_persistence else None))
        return scheduled, 200 if scheduled.get("success") else 202
    owner = str((payload or {}).get("owner_user_id") or "").strip()
    chat = str((payload or {}).get("chat_id") or "").strip()
    trigger = str((payload or {}).get("trigger") or "").strip()
    trigger_id = str((payload or {}).get("trigger_id") or "").strip()
    trigger_at = str((payload or {}).get("trigger_timestamp") or "").strip()
    if owner != chat or owner not in _allowed_user_ids(source) or not trigger_id or not trigger_at:
        return _gateway_result(False, "rootline_reassessment_binding_invalid", policy, 403)
    if specialist_loader is None:
        from modules.oom_sakkie.rootline_operational_adapter import recover_pending_manager_rootline_observation
        recovery = recover_pending_manager_rootline_observation(
            database_url=str(source.get("DATABASE_URL") or "") or None,
            owner_user_id=owner, chat_id=chat, provider_message_id="3717")
        if recovery.get("success") is not True:
            return {"success": False, "status": str(recovery.get("status") or
                "rootline_manager_observation_recovery_failed"), "hardware_commands": 0,
                "telegram_sends": 0, "writes_farm_data": False}, 202
        from modules.telemetry.rootline_specialist_result import refresh_current_rootline_specialist_result
        specialist_loader = refresh_current_rootline_specialist_result
    if state_store is None:
        from modules.oom_sakkie.rootline_reassessment_store import rootline_reassessment_state_store
        state_store = rootline_reassessment_state_store
    result = reassess_rootline(owner_user_id=owner, chat_id=chat, trigger=trigger,
        specialist_loader=specialist_loader, state_store=state_store,
        routine_plan=routine_plan, now=scheduler_now,
        language="af" if str((payload or {}).get("language") or "").casefold().startswith("af") else "en")
    if not result.get("notify_owner"):
        return result, 200 if result.get("success") else 202
    parsed = {"telegram_user_id": owner, "telegram_chat_id": chat,
        "provider_message_id": f"scheduled:{trigger_id}", "provider_timestamp": trigger_at,
        "semantic": {"domain": "water_energy", "intent": "rootline_reassessment",
                     "language": str((payload or {}).get("language") or "en")}}
    deliver = family_delivery or deliver_family_result
    delivery = deliver(parsed, {**result, "status": result["status"]}, specialist="ROOTLINE",
        mission_id=result["notification_identity"], card_mission_id=result["notification_identity"])
    delivery_proof = {"provider_delivery_confirmed": bool(delivery.get("telegram_message_id"))
        and (delivery.get("success") is True or delivery.get("provider_delivery_confirmed") is True),
        "provider_delivery_ambiguous": "ambiguous" in str(delivery.get("status") or ""),
        "provider_message_id": str(delivery.get("telegram_message_id") or ""),
        "provider_timestamp": str(delivery.get("provider_timestamp") or "")}
    recorded = record_reassessment_delivery(identity=result["notification_identity"], owner_user_id=owner,
        chat_id=chat, material_digest=result["material_digest"],
        operating_date=str(result.get("operating_date") or ""),
        result_id=str(result.get("result_id") or ""),
        evidence_generation=str(result.get("evidence_generation") or ""),
        delivery=delivery_proof, state_store=state_store)
    return {**result, "delivery": delivery, "delivery_record": recorded,
            "telegram_sends": int(delivery.get("telegram_sends") or 0)}, 200 if delivery_proof["provider_delivery_confirmed"] else 202


def _health_gateway_response(parsed, policy, health_result, health_status):
    answer = str(health_result.get("answer") or "")
    body, _ = _gateway_result(
        health_result.get("success") is True,
        str(health_result.get("status") or "health_loss_contained"),
        policy, health_status)
    delivery = ({"success": True, "telegram_sends": 0, "telegram_edits": 0,
                 "status": "owner_delivery_suppressed_existing_card_unchanged"}
                if health_result.get("suppress_owner_delivery") is True else
                deliver_family_result(
                    parsed, health_result, specialist="HERDMASTER",
                    mission_id=str(health_result.get("mission_id") or ""),
                    card_mission_id=str(health_result.get("card_mission_id") or "")))
    delivery = _bind_protected_preview_card(health_result, delivery)
    body.update({
        "telegram_user_id": parsed["telegram_user_id"],
        "telegram_chat_id": parsed["telegram_chat_id"],
        "text": parsed.get("text", ""), "answer": answer, "message": health_result,
        "records_audit_trace": health_result.get("records_audit_trace") is True,
        "audit_trace_status": "stored" if health_result.get("records_audit_trace") is True else "not_written",
        "reply": {"chat_id": parsed["telegram_chat_id"], "text": answer,
                  "parse_mode": "HTML", "sends_telegram": False},
        "delivery": delivery, "reply_transport": "backend_handles_owner_task_delivery",
        "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
    })
    return body, health_status if delivery.get("success") else 202


def _protected_gateway_response(parsed, policy, result, status):
    parsed = _retained_callback_delivery_parsed(parsed,result)
    from modules.oom_sakkie.herdmaster_litter_weaning_runtime import weaning_delivery_input
    parsed = weaning_delivery_input(parsed, result)
    from modules.oom_sakkie.herdmaster_litter_first_treatment_runtime import first_treatment_delivery_input
    parsed = first_treatment_delivery_input(parsed, result)
    delivery = ({"success": True, "telegram_sends": 0, "telegram_edits": 0,
                 "status": "protected_replay_noop"}
                if result.get("suppress_owner_delivery") or not str(result.get("answer") or "").strip() else deliver_family_result(
                    parsed, result, specialist=str(result.get("specialist") or "HERDMASTER"),
                    mission_id=str(result.get("mission_id") or ""),
                    card_mission_id=str(result.get("card_mission_id") or result.get("mission_id") or "")))
    if result.get("callback_token") and not result.get("suppress_owner_delivery"):
        delivery = _bind_protected_preview_card(result, delivery)
    body, _ = _gateway_result(result.get("success") is True,
        str(result.get("status") or "protected_action_contained"), policy, status)
    body.update({"telegram_user_id": parsed["telegram_user_id"],
        "telegram_chat_id": parsed["telegram_chat_id"], "text": parsed.get("text", ""),
        "answer": result.get("answer", ""), "message": result, "delivery": delivery,
        "records_audit_trace": True, "reply_transport": "backend_handles_owner_task_delivery",
        "sends_telegram": int(delivery.get("telegram_sends") or 0) > 0,
        "writes": result.get("writes_farm_data") is True})
    return body, status if delivery.get("success") else (503 if result.get("success") else 202)


class TelegramPayloadError(ValueError):
    """An authenticated transport supplied a conflicting or malformed envelope."""


def parse_telegram_gateway_payload(payload):
    if not isinstance(payload, dict):
        raise TelegramPayloadError("telegram_payload_malformed")
    native_keys = {"message", "callback_query", "edited_message", "channel_post", "edited_channel_post"}
    present = native_keys.intersection(payload)
    if not present:
        return _parse_legacy_flat_telegram_payload(payload)
    if len(present) != 1 or present.intersection({"edited_message", "channel_post", "edited_channel_post"}):
        raise TelegramPayloadError("telegram_original_envelope_required")
    callback = payload.get("callback_query") if "callback_query" in payload else None
    if callback is not None and not isinstance(callback, dict):
        raise TelegramPayloadError("telegram_payload_malformed")
    message = callback.get("message") if callback is not None else payload.get("message")
    if not isinstance(message, dict):
        raise TelegramPayloadError("telegram_payload_malformed")
    sender = callback.get("from") if callback is not None else message.get("from")
    chat = message.get("chat")
    if (not isinstance(sender, dict) or not isinstance(chat, dict)
            or not sender.get("id") or isinstance(sender.get("id"), (bool, dict, list))
            or not chat.get("id") or isinstance(chat.get("id"), (bool, dict, list))
            or not isinstance(chat.get("type"), str) or sender.get("is_bot")):
        raise TelegramPayloadError("telegram_native_identity_malformed")
    media_kinds = {"voice", "audio", "photo", "video", "document", "animation", "video_note", "sticker"}
    if len(media_kinds.intersection(message)) > 1:
        raise TelegramPayloadError("telegram_native_content_conflict")
    message_identity = message.get("message_id")
    if message_identity is not None and (type(message_identity) not in (int, str)
            or not str(message_identity).isascii() or not str(message_identity).isdigit()
            or len(str(message_identity)) > 20 or int(message_identity) <= 0):
        raise TelegramPayloadError("telegram_native_provider_identity_malformed")
    text = message.get("text", message.get("caption", ""))
    if not isinstance(text, str):
        raise TelegramPayloadError("telegram_native_text_malformed")
    reply = message.get("reply_to_message") or {}
    if not isinstance(reply, dict):
        raise TelegramPayloadError("telegram_native_reply_malformed")
    stamp = ""
    if "date" in message:
        if type(message["date"]) is not int or message["date"] <= 0:
            raise TelegramPayloadError("telegram_native_time_malformed")
        try:
            stamp = datetime.fromtimestamp(message["date"], timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            raise TelegramPayloadError("telegram_native_time_malformed") from None
    user_id, chat_id, chat_type = str(sender["id"]), str(chat["id"]), chat["type"]
    message_id = str(message.get("message_id") or "")
    callback_id = str(callback.get("id") or "") if callback is not None else ""
    callback_data = str(callback.get("data") or "") if callback is not None else ""
    reply_id = message_id if callback is not None else str(reply.get("message_id") or "")
    expected = {"text": text, "telegram_user_id": user_id, "from_user_id": user_id,
        "telegram_chat_id": chat_id, "chat_id": chat_id, "telegram_chat_type": chat_type,
        "session_id": chat_id, "message_id": message_id, "telegram_message_id": message_id,
        "provider_message_id": callback_id if callback is not None else message_id,
        "reply_to_message_id": reply_id, "callback_query_id": callback_id,
        "callback_data": callback_data}
    if callback is None:
        expected["provider_timestamp"] = stamp
    for key, value in expected.items():
        if key not in payload:
            continue
        copied = str(payload[key])
        if key == "text":
            matches = copied.strip() == value.strip()
        elif key == "session_id":
            matches = copied in {value, "telegram-" + value}
        elif key == "provider_timestamp" and stamp:
            try:
                copied_time = datetime.fromisoformat(copied.replace("Z", "+00:00"))
                matches = (copied_time.tzinfo is not None
                    and copied_time.astimezone(timezone.utc).isoformat() == stamp)
            except ValueError:
                matches = False
        else:
            matches = copied == value
        if not matches:
            raise TelegramPayloadError("telegram_native_flat_conflict")
    for key, value in (("from", sender), ("chat", chat)):
        if key in payload and payload[key] != value:
            raise TelegramPayloadError("telegram_native_flat_conflict")
    return {"text": text.strip()[:MAX_TELEGRAM_TEXT_CHARS],
        "telegram_user_id": user_id, "telegram_chat_id": chat_id,
        "telegram_chat_type": chat_type, "session_id": "telegram-" + chat_id,
        "provider_message_id": expected["provider_message_id"],
        "provider_timestamp": datetime.now(timezone.utc).isoformat() if callback is not None else stamp,
        "source_card_timestamp": stamp if callback is not None else "",
        "reply_to_message_id": reply_id, "callback_query_id": callback_id,
        "callback_data": callback_data}


def _parse_legacy_flat_telegram_payload(payload):
    payload = payload or {}
    callback = payload.get("callback_query") if isinstance(payload.get("callback_query"), dict) else {}
    message = callback.get("message") or payload.get("message") or payload.get("edited_message") or {}
    from_user = callback.get("from") or message.get("from") or payload.get("from") or {}
    chat = message.get("chat") or payload.get("chat") or {}
    text = payload.get("text") or message.get("text") or message.get("caption") or ""
    telegram_user_id = payload.get("telegram_user_id") or payload.get("from_user_id") or from_user.get("id") or ""
    telegram_chat_id = payload.get("telegram_chat_id") or payload.get("chat_id") or chat.get("id") or ""
    session_id = payload.get("session_id") or telegram_chat_id or telegram_user_id or ""
    telegram_chat_type = payload.get("telegram_chat_type") or chat.get("type") or ""
    if not telegram_chat_type and str(telegram_chat_id) == str(telegram_user_id):
        telegram_chat_type = "private"
    return {
        "text": str(text or "").strip()[:MAX_TELEGRAM_TEXT_CHARS],
        "telegram_user_id": str(telegram_user_id or "").strip()[:80],
        "telegram_chat_id": str(telegram_chat_id or "").strip()[:80],
        "telegram_chat_type": str(telegram_chat_type or "").strip()[:20],
        "session_id": f"telegram-{str(session_id or '').strip()[:100]}",
        "provider_message_id": str(callback.get("id") if callback else
            message.get("message_id") or payload.get("message_id") or "").strip()[:120],
        "provider_timestamp": (datetime.now(timezone.utc).isoformat() if callback else
            datetime.fromtimestamp(float(message.get("date")), timezone.utc).isoformat()
            if isinstance(message.get("date"), (int, float)) else ""),
        "source_card_timestamp": (datetime.fromtimestamp(float(message.get("date")), timezone.utc).isoformat()
            if callback and isinstance(message.get("date"), (int, float)) else ""),
        "reply_to_message_id": str(
            message.get("message_id") if callback else
            (message.get("reply_to_message") or {}).get("message_id") or ""
        ).strip()[:120],
        "callback_query_id": str(callback.get("id") or payload.get("callback_query_id") or "").strip()[:120],
        "callback_data": str(callback.get("data") or payload.get("callback_data") or "").strip()[:240],
    }


def _acknowledge_family_callback(callback_query_id, source):
    callback_query_id = str(callback_query_id or "").strip()
    token = _owner_task_bot_token(source)
    if not callback_query_id or not token:
        return {"success": False, "status": "family_callback_acknowledgement_unavailable"}
    try:
        from modules.sales.sam_live_stock_launch_control import _telegram_api
        response = _telegram_api(token, "answerCallbackQuery", {"callback_query_id": callback_query_id})
    except Exception:
        return {"success": False, "status": "family_callback_acknowledgement_failed"}
    return {"success": response.get("ok") is True,
        "status": "family_callback_acknowledged" if response.get("ok") is True
                  else "family_callback_acknowledgement_failed"}


def _retained_callback_delivery_parsed(parsed, result):
    binding = result.get("delivery_callback_binding") or {}
    expected = {"owner_user_id":str(parsed.get("telegram_user_id") or ""),
        "chat_id":str(parsed.get("telegram_chat_id") or ""),
        "provider_message_id":str(parsed.get("provider_message_id") or ""),
        "reply_to_message_id":str(parsed.get("reply_to_message_id") or "")}
    if (parsed.get("callback_query_id") and binding.get("provider_timestamp")
            and all(str(binding.get(key) or "") == value for key,value in expected.items())):
        return {**parsed,"provider_timestamp":str(binding["provider_timestamp"])}
    return parsed


def _send_owner_task_telegram(chat_id, text, source):
    from modules.sales.sam_live_stock_launch_control import _telegram_api
    token = _owner_task_bot_token(source)
    if not token:
        return {"success": False, "status": "owner_task_telegram_token_not_configured",
                "delivery_definitely_not_sent": True}
    try:
        response = _telegram_api(token, "sendMessage", {
            "chat_id": str(chat_id), "text": str(text), "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
    except Exception:
        return {"success": False, "status": "owner_task_telegram_delivery_ambiguous"}
    result = response.get("result") if isinstance(response, dict) else {}
    message_id = str((result or {}).get("message_id") or "")
    provider_date = (result or {}).get("date")
    provider_timestamp = (datetime.fromtimestamp(int(provider_date), tz=timezone.utc).isoformat()
                          if provider_date is not None else "")
    return {"success": response.get("ok") is True and bool(message_id),
            "status": "owner_task_telegram_delivered" if message_id else "owner_task_telegram_delivery_unconfirmed",
            "delivery_definitely_not_sent": response.get("ok") is False and not message_id,
            "telegram_message_id": message_id,
            "provider_timestamp": provider_timestamp}


def _owner_task_bot_token(source):
    return str(source.get("SAM_LIVE_STOCK_TELEGRAM_BOT_TOKEN")
               or source.get("OOM_SAKKIE_TELEGRAM_BOT_TOKEN") or "").strip()


def _gateway_result(success, status, policy, status_code):
    return {
        "success": success,
        "status": status,
        "mode": "telegram_read_only_gateway",
        "telegram_gateway": policy,
        "sends_telegram": False,
        "reply_transport": "caller_handles_telegram_send",
        "deterministic_only": policy.get("deterministic_only", True),
        "can_trigger_outbound_llm": policy.get("can_trigger_outbound_llm", False),
        "writes": False,
        "records_audit_trace": False,
        "audit_trace_mode": policy.get("audit_trace_mode", "tool_dependent"),
        "writes_note": policy.get("writes_note", ""),
        "dispatch_enabled": False,
        "changes_runtime_now": False,
        "changes_prompt_now": False,
        "physical_controls_enabled": False,
        "customer_public_output_enabled": False,
    }, status_code


def _token_matches(headers, environ=None):
    source = environ if environ is not None else os.environ
    expected = str(source.get(TOKEN_ENV, "") or "").strip()
    if not expected:
        return False
    authorization = str(_header_value(headers, "Authorization") or "").strip()
    bearer_prefix = "Bearer "
    if authorization.startswith(bearer_prefix) and hmac.compare_digest(authorization[len(bearer_prefix):].strip(), expected):
        return True
    provided = str(_header_value(headers, "X-Oom-Sakkie-Telegram-Token") or "").strip()
    return hmac.compare_digest(provided, expected)


def _header_value(headers, name):
    if hasattr(headers, "get"):
        return headers.get(name) or headers.get(name.lower()) or headers.get(name.upper())
    return ""


def _allowed_user_ids(source):
    raw = str(source.get(ALLOWED_USER_IDS_ENV, "") or "")
    return {
        item.strip()
        for item in raw.split(",")
        if item.strip()
    }


def _env_truthy(value):
    return str(value or "").strip().lower() in TRUTHY


def _check(name, passed, note):
    return {
        "name": name,
        "pass": bool(passed),
        "note": note,
    }


def _auth_locked(now=None):
    now = time.monotonic() if now is None else now
    return now < _AUTH_LOCKED_UNTIL


def _record_auth_failure(now=None):
    global _AUTH_LOCKED_UNTIL
    now = time.monotonic() if now is None else now
    cutoff = now - AUTH_FAILURE_WINDOW_SECONDS
    kept = [stamp for stamp in _AUTH_FAILURE_TIMES if stamp >= cutoff]
    kept.append(now)
    _AUTH_FAILURE_TIMES[:] = kept
    if len(_AUTH_FAILURE_TIMES) >= AUTH_FAILURE_LIMIT:
        _AUTH_LOCKED_UNTIL = now + AUTH_LOCKOUT_SECONDS


def _reset_auth_rate_limit_for_tests():
    global _AUTH_LOCKED_UNTIL
    _AUTH_FAILURE_TIMES.clear()
    _AUTH_LOCKED_UNTIL = 0.0
