"""Recover verified device notices on ROOTLINE's existing minute and delivery rails."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from hashlib import sha256
from modules.telemetry.rootline_device_registry import get_device_contract

from modules.telemetry.rootline_cycle_budget import remaining_seconds, RootlineCycleDeadlineExceeded
from modules.telemetry.rootline_irrigation_execution_store import rootline_irrigation_execution_store


def transition(row):
    """Only canonical verified edges qualify; receipts and live-state guesses do not."""
    if not isinstance(row, dict):
        return None
    action = row.get("action")
    from modules.telemetry.rootline_command_acceptance import command_execution, accepted, duty_closed, active_command, moment
    if command_execution(row):
        identity = ("BOREHOLE-1-MINI-R4-CH1" if "borehole" in str(action) else
            row.get("auxiliary_device_id") or row.get("zone_id"))
        contract = get_device_contract(identity)
        if not row.get("event_id") or not contract or any(row.get(k) != contract.get(k) for k in ("device_id", "channel")):
            return None
        if action in {"mark_active", "mark_auxiliary_active", "mark_borehole_active"}:
            if accepted(row.get("command_on_receipt"), row, "ON"):
                state, at = "Started", row["command_on_receipt"]["accepted_at"]
                from modules.telemetry.rootline_camp_confirmation import camp_command, confirmed
                if camp_command(row):
                    state = "Started" if confirmed(row) else "Requested"
                    if state == "Started":
                        proof = row["controller_confirmation"]
                        at = ((proof.get("controller_acceptance") or {}).get("responded_at")
                            or (proof.get("reported_confirmation") or {}).get("reported_at")
                            or proof["report"]["reported_at"])
            elif action == "mark_borehole_active" and active_command(row):
                state, at = "Adopted", row["claimed_at"]
            else:
                return None
        elif action in {"record_completed", "record_auxiliary_completed", "record_auxiliary_control_pulse_stopped", "record_borehole_completed"} and duty_closed(row):
            state, at = ("Stopped" if action == "record_borehole_completed" else "Completed"), row["command_off_receipt"]["accepted_at"]
            from modules.telemetry.rootline_camp_confirmation import camp_command
            from modules.telemetry.rootline_command_acceptance import program_completed
            if (camp_command(row) and not program_completed(row)
                    and (row.get("controller_confirmation_required") is True or row.get("controller_contradiction"))):
                state = "Interrupted"
        else:
            return None
        return state, {**row, "notification_identity": f"{row['execution_id']}:{state}", "notification_observed_at": at}
    if action in {"mark_active", "mark_auxiliary_active"}:
        proof, state = row.get("start_evidence"), "Started"
    elif action == "mark_borehole_active":
        proof, state = row.get("provider_start_evidence"), "Started"
    elif action in {"record_completed", "record_auxiliary_completed", "record_auxiliary_control_pulse_stopped"}:
        proof = row.get("shutdown_evidence")
        state = "Stopped" if row.get("state") in {"Stopped", "Paused", "ControlPulseStopped"} else "Completed"
        if row.get("shutdown_verified") is not True:
            return None
    elif action == "record_borehole_completed":
        proof, state = row.get("provider_final_off_evidence"), "Stopped"
        if row.get("shutdown_verified") is not True:
            return None
    elif action == "record_eskom_completed":
        proof = row.get("readback")
        state = {"ON": "Started", "OFF": "Stopped"}.get(row.get("desired_state"))
    else:
        return None
    expected = "ON" if state == "Started" else "OFF"
    if (not state or not isinstance(proof, dict) or proof.get("authoritative") is not True
            or proof.get("state") != expected or not row.get("execution_id") or not row.get("event_id")
            or not isinstance(row.get("device_id"), str) or not row["device_id"].strip()
            or proof.get("device_id") != row.get("device_id")):
        return None
    if action != "record_eskom_completed":
        if type(row.get("channel")) is not int or type(proof.get("channel")) is not int:
            return None
        if action in {"mark_borehole_active", "record_borehole_completed"}:
            identity = "BOREHOLE-1-MINI-R4-CH1"
        elif action in {"mark_active", "record_completed"}:
            identity = row.get("zone_id")
        else:
            identity = row.get("auxiliary_device_id")
            if identity not in {"FERTILIZER-MIXER-CH2", "FERTILIZER-INJECTION-CH1"}:
                return None
        contract = get_device_contract(identity)
        if (not contract or row["device_id"] != contract["device_id"]
                or row["channel"] != contract["channel"] or proof["channel"] != contract["channel"]):
            return None
    stamp = proof.get("retrieved_at") or proof.get("observed_at") or proof.get("received_at")
    try:
        observed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if observed.tzinfo is None:
            return None
    except (ValueError, TypeError):
        return None
    return state, {**row, "notification_identity": f"{row['execution_id']}:{state}",
        "notification_observed_at": observed.isoformat()}


def recover_transition_notifications(*, notify, now=None, store=rootline_irrigation_execution_store, owner_user_id=None, chat_id=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("aware_time_required")
    result = {"success": True, "status": "rootline_transition_notifications_observed",
        "telegram_sends": 0, "notification_count": 0, "hardware_commands": 0}
    recipient = {"owner_user_id": owner_user_id, "chat_id": chat_id}
    if not isinstance(owner_user_id, str) or not owner_user_id or owner_user_id != chat_id:
        return {**result, "success": False, "status": "notification_recipient_unproven"}
    remaining_seconds(minimum=5)
    loaded = store("load_notification_transitions", recipient)
    if isinstance(loaded, dict) and loaded.get("epoch") is None:
        claimed = store("claim_notification_recovery_epoch", {})
        if not isinstance(claimed, dict) or claimed.get("success") is not True:
            raise ValueError("notification_recovery_epoch_unproven")
        loaded = store("load_notification_transitions", recipient)
    if not isinstance(loaded, dict) or not loaded.get("epoch") or not isinstance(loaded.get("transitions"), list):
        raise ValueError("notification_transitions_unavailable")
    if loaded.get("scan_complete") is False:
        return {**result, "success": False, "status": loaded.get("status") or "notification_scan_incomplete"}
    rows = loaded["transitions"]
    for item in rows:
        try:
            remaining_seconds(minimum=5)
        except RootlineCycleDeadlineExceeded:
            return {**result, "success": False, "status": "rootline_transition_notifications_deferred"}
        event = item.get("transition") or {}
        prior = item.get("notification") or {}
        envelope_id = item.get("review_event_id") or event.get("event_id")
        projected = transition(event)
        if event.get("event_id") != envelope_id:
            projected = None
        if prior.get("delivery_confirmed") is True or prior.get("delivery_ambiguous") is True or prior.get("notification_projection_rejected") is True:
            continue
        if not projected:
            stored = store("record_notification_delivery", {**event,
                "transition_event_id": envelope_id,
                "execution_id": event.get("execution_id") or "ROOTLINE-NOTIFICATION-REJECTED-" + sha256(str(envelope_id).encode()).hexdigest(),
                "delivery_confirmed": False,
                "delivery_ambiguous": False, "notification_projection_rejected": True,
                "notification_rejection_reason": "exact_authoritative_timestamped_switch_edge_unproven",
                "next_action_owner": "ROOTLINE", "delivery_state": "verification_required"})
            result.update(success=False, status="rootline_transition_evidence_unproven")
            if not isinstance(stored, dict) or stored.get("success") is not True:
                return {**result, "status": "rootline_transition_rejection_persistence_unproven"}
            continue
        state, payload = projected
        proof = (str(prior.get("event_id") or "")
            if prior.get("delivery_definitely_not_sent") is True else "")
        # Family delivery owns the atomic attempt, confirmed replay and ambiguity
        # boundary. Never make a new identity to get around its pending attempt.
        disposition = store("load_notification_disposition", {**recipient,
            "transition": event, "review_event_id": envelope_id})
        if not isinstance(disposition, dict) or disposition.get("checked") is not True:
            return {**result, "success": False, "status": "notification_disposition_unavailable"}
        if disposition.get("suppressed") is True:
            continue
        delivery = notify(state, payload, retry_proof_identity=proof)
        confirmed = bool(delivery.get("provider_delivery_confirmed") is True and delivery.get("provider_message_id"))
        definitely_not_sent = delivery.get("delivery_definitely_not_sent") is True
        deferred = delivery.get("status") == "family_message_cycle_deadline_deferred"
        if deferred:
            return {**result, "success": False, "status": "rootline_transition_notifications_deferred"}
        ambiguous = not confirmed and not definitely_not_sent
        record = {**payload, "notification_state": state, "transition_event_id": envelope_id,
            "delivery_confirmed": confirmed, "delivery_ambiguous": ambiguous,
            "delivery_definitely_not_sent": definitely_not_sent,
            "provider_message_id": str(delivery.get("provider_message_id") or "")}
        stored = store("record_notification_delivery", record)
        result["telegram_sends"] += int(delivery.get("telegram_sends") or 0)
        result["notification_count"] += int(confirmed)
        if not isinstance(stored, dict) or stored.get("success") is not True or not confirmed:
            result.update(success=False, status="rootline_transition_notification_unconfirmed")
    return result


def compose_transition_notice(state, execution, *, language="en"):
    from modules.oom_sakkie.rootline_activity_presentation import activity_notice
    return activity_notice(state, execution, language=language)


# Provider notices share the existing minute and family-delivery rails. They
# never enter transition(), which still requires an authoritative switch edge.
def provider_availability_text(availability, *, language="en", command_mode=None):
    from modules.telemetry.rootline_provider_availability import CONTRACT
    af = str(language).casefold().startswith("af")
    if not isinstance(availability, dict) or availability.get("contract") != CONTRACT:
        return ""
    if command_mode is None:
        from modules.telemetry.rootline_command_acceptance import enabled
        command_mode = enabled()
    if command_mode and availability.get("status") == "unavailable":
        return ("Die eWeLink-statuslesingsdiens is onbeskikbaar. Dit is apart van Home Assistant se "
            "opdraggebaseerde werking. Daardie pligte gebruik aanvaarde AAN/AF-opdragte binne die bestaande "
            "perke; geen afsonderlike skakelaarlesing word daarvoor vereis nie. Fisiese toestand en "
            "waterlewering bly onbevestig. Werklike opdragmislukkings word apart gemeld." if af else
            "The eWeLink status-reading service is unavailable. This is separate from Home Assistant "
            "command-based operation. Those duties use accepted ON/OFF commands within the existing limits; "
            "separate switch readback is not required for them. Physical state and water delivery remain "
            "unverified. Actual command failures are reported separately.")
    if availability.get("status") in {"unknown", "unobserved"}:
        return ("Die jongste skakelaarstatusdiens kon nie uit die rekords bevestig word nie."
            if af else "The latest switch-status service availability could not be verified from the records.")
    if availability.get("status") == "restored":
        from modules.telemetry.rootline_provider_availability import _time
        times = [_time(row.get("restored_at")) for row in availability.get("scopes", [])
            if isinstance(row, dict) and row.get("state") == "restored"]
        times = [stamp for stamp in times if stamp is not None]
        if not times:
            return ("Huidige skakelaarstatus is onbevestig." if af else "Current switch-status availability is unverified.")
        stamp = max(times).astimezone(ZoneInfo("Africa/Johannesburg")).strftime("%d %b %H:%M SAST")
        if command_mode:
            return (f"Die laaste volledige eWeLink-herstelkontrole het op {stamp} geslaag. Home Assistant se "
                "opdragpligte bly apart; dit bewys nie fisiese toestand of waterlewering nie." if af else
                f"The last complete eWeLink recovery check succeeded at {stamp}. Home Assistant command "
                "duties remain separate; this does not prove physical state or water delivery.")
        return (f"Die laaste volledige herstelkontrole het op {stamp} geslaag. Nuwe werk vereis steeds "
                "vars statusbevestiging; dié rekord bewys nie die huidige toesteltoestand nie." if af else
                f"The last complete recovery check succeeded at {stamp}. New work still requires fresh "
                "status verification; this record does not prove the current device state.")
    if availability.get("status") != "unavailable":
        return ""
    return ("Vars skakelaarstatus is tans nie beskikbaar nie. Nuwe outomatiese beginaksies wat "
        "dié bevestiging vereis, bly teruggehou. Bestaande AF-opdragte word steeds probeer; "
        "AF bly onbevestig totdat 'n geldige lesing dit bewys. ROOTLINE probeer outomaties "
        "weer volgens die diens se wagtyd. Die diens se hersteltyd is onbekend." if af else
        "Fresh switch-status verification is unavailable. New automatic starts that require "
        "that verification remain held. Existing OFF duties are still attempted; OFF remains "
        "unconfirmed until valid readback proves it. ROOTLINE retries automatically under the "
        "provider backoff. The provider's recovery time is unknown.")


def compose_provider_notice(state, payload, *, language="en"):
    from modules.telemetry.rootline_provider_availability import CONTRACT, _time
    import html
    af = str(language).casefold().startswith("af")
    observed = _time(payload.get("restored_at") if state == "ProviderRestored" else payload.get("outage_started_at"))
    stamp = observed.astimezone(ZoneInfo("Africa/Johannesburg")).strftime("%d %b %H:%M SAST") if observed else "Unknown"
    if state == "ProviderRestored":
        return (("<b>ROOTLINE — STATUSLESINGS HERSTEL</b>" if af else
            "<b>ROOTLINE — STATUS READINGS RESTORED</b>") + "\n\n" +
            (f"'n Volledige skakelaarstatuskontrole het op {stamp} geslaag. Dit bevestig toegang "
             "tot statuslesings op daardie tydstip, nie die huidige toestand, hervatte besproeiing, gelewerde water of veilige AF vir elke toestel nie. "
             "ROOTLINE herbeoordeel die werk outomaties." if af else
             f"A complete switch-status check succeeded at {stamp}. This confirms access to status "
             "readings at that time, not the current state, resumed irrigation, delivered water or safe OFF for every device. "
             "ROOTLINE reassesses the work automatically."))
    if state == "ProviderSafety" and payload.get("provider") == "home_assistant":
        label = str(payload.get("duty_label") or "Equipment duty")
        if af:
            label = {"Fertilizer mixer": "Kunsmismenger", "Fertilizer injector": "Kunsmisinspuiter",
                "Borehole AC backup": "Boorgat se AC-rugsteun", "Equipment duty": "Toerustingplig"}.get(label, label.replace(" Camp", " Kamp"))
        label = html.escape(label)
        off = payload.get("severity") == "off_command_unaccepted"
        detail = ((f"{label}: aanvaarding van die AF-opdrag is onbevestig." if af else
            f"{label}: acceptance of the OFF command is unconfirmed.") if off else
            (f"{label}: die opdraguitkoms is onbevestig." if af else f"{label}: the command outcome is unconfirmed."))
        return (("<b>ROOTLINE — OPDRAG BENODIG AANDAG</b>" if af else
            "<b>ROOTLINE — COMMAND NEEDS ATTENTION</b>") + "\n\n" + detail + " " +
            ("Die AF-opdragplig bly oop en outomatiese hergebruik is teruggehou. Fisiese toestand bly "
             "onbevestig. Hierdie waarskuwing gaan oor die opdraguitkoms, nie die eWeLink-statuslesingsdiens nie." if af else
             "The OFF-command duty remains open and automatic reuse is contained. Physical state remains "
             "unverified. This alert concerns the command outcome, not the eWeLink status-reading service."))
    text = provider_availability_text({"contract": CONTRACT, "status": "unavailable"}, language=language,
        command_mode=payload.get("home_assistant_command_mode") is True)
    if state == "ProviderSafety":
        label = str(payload.get("duty_label") or "Equipment duty")
        if af:
            label = {"Fertilizer mixer": "Kunsmismenger", "Fertilizer injector": "Kunsmisinspuiter",
                "Borehole AC backup": "Boorgat se AC-rugsteun", "Equipment duty": "Toerustingplig"}.get(label, label.replace(" Camp", " Kamp"))
        label = html.escape(label)
        overdue = payload.get("severity") == "off_unverified"
        detail = ((f"{label}: die AF-sperdatum is verby of afskakeling is onseker." if af else
                   f"{label}: the OFF deadline has passed or shutdown is uncertain.") if overdue else
                  (f"{label}: 'n bestaande toerustingplig benodig steeds bevestiging." if af else
                   f"{label}: an existing equipment duty still needs verification."))
        return (("<b>ROOTLINE — DRINGENDE STATUSGAPING</b>" if af else
                 "<b>ROOTLINE — URGENT STATUS GAP</b>") + "\n\n" + detail + " " + text + " " +
                ("Kontroleer die plaaslike toestand slegs indien dit veilig is en meld enige gevaar."
                 if af else "Check the local situation only if it is safe, and report any danger."))
    return (("<b>ROOTLINE — STATUSLESINGS ONBESKIKBAAR</b>" if af else
             "<b>ROOTLINE — STATUS READINGS UNAVAILABLE</b>") + "\n\n" + text + " " +
            (f"Aangeteken sedert {stamp}." if af else f"Recorded since {stamp}."))


def _provider_duties(store, now):
    from modules.telemetry.rootline_provider_availability import _time
    from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS
    rows = [store("load_active", None), store("load_active_borehole", None)]
    auxiliaries = store("load_active_auxiliaries", None)
    if not isinstance(auxiliaries, list):
        raise ValueError("provider_duty_evidence_unavailable")
    rows.extend(auxiliaries)
    duties = []
    for row in rows:
        if row is None:
            continue
        if not isinstance(row, dict) or not row.get("execution_id"):
            raise ValueError("provider_duty_evidence_invalid")
        # A proven no-send claim is not running equipment.
        if row.get("on_not_dispatched") is True:
            continue
        zone = row.get("zone_id")
        label = (str(zone)[0] + " Camp") if zone in set(IRRIGATION_ZONE_IDS) else {
            "FERTILIZER-MIXER-CH2": "Fertilizer mixer",
            "FERTILIZER-INJECTION-CH1": "Fertilizer injector"}.get(row.get("auxiliary_device_id"), "Borehole AC backup" if
                "borehole" in str(row.get("action") or "") else "Equipment duty")
        from modules.telemetry.rootline_command_acceptance import MODE, command_execution, active_command, accepted, duty_closed
        if row.get("acceptance_mode") == MODE:
            identity = zone or row.get("auxiliary_device_id") or "BOREHOLE-1-MINI-R4-CH1"
            contract = get_device_contract(identity)
            if (not command_execution(row) or not contract or not row.get("event_id")
                    or any(row.get(k) != contract.get(k) for k in ("device_id", "channel"))):
                raise ValueError("command_notice_duty_binding_invalid")
            # Irrigation already has its own canonical Intervention notice.
            # Never duplicate that alert or attach its duty to eWeLink outages.
            if zone in set(IRRIGATION_ZONE_IDS):
                continue
            action = ("load_borehole_off_attempts" if row["device_id"] == "1002851416" else
                "load_auxiliary_off_attempts" if row.get("auxiliary_device_id") else "load_off_attempts")
            outcomes = store(action, row["execution_id"])
            if not isinstance(outcomes, list) or any(not isinstance(item, dict) or
                    item.get("execution_id") != row["execution_id"] for item in outcomes):
                raise ValueError("command_notice_off_evidence_unavailable")
            # Accepted OFF may be awaiting its terminal write. Do not turn that
            # persistence delay or unknown physical state into a command alarm.
            if (duty_closed(row) and _time(row["command_off_receipt"]["accepted_at"]) <= now) or any(accepted(item.get("outcome"), row, "OFF")
                    and _time(item["outcome"]["accepted_at"]) <= now for item in outcomes):
                continue
            deadline = _time(row.get("primary_stop_deadline"))
            off_due = (bool(outcomes) or row.get("stop_requested") is True
                or str(row.get("state") or "").casefold() in {"stopping", "shutdownuncertain", "ambiguous"}
                or (deadline is not None and deadline <= now))
            started = _time((row.get("command_on_receipt") or {}).get("accepted_at") or row.get("claimed_at"))
            severity = ("off_command_unaccepted" if off_due else
                "active_duty" if started is not None and started <= now and active_command(row, now=now)
                else "command_outcome_unconfirmed")
            duties.append({"duty_id": str(row["execution_id"]), "duty_label": label, "severity": severity,
                "provider": "home_assistant", "failure_event_id": row["event_id"],
                "claimed_at": row.get("claimed_at"), "primary_stop_deadline": row.get("primary_stop_deadline")})
            continue
        deadline = _time(row.get("primary_stop_deadline"))
        severity = "off_unverified" if ((deadline and deadline <= now) or
            row.get("state") in {"Stopping", "ShutdownUncertain", "Ambiguous"}) else "active_duty"
        duties.append({"duty_id": str(row["execution_id"]), "duty_label": label, "severity": severity})
    return sorted(duties, key=lambda row: (row["duty_id"], row["severity"]))


def _command_notice_scope(duty):
    """A command-duty alert, never an invented provider-outage ledger event."""
    key = sha256(("home_assistant|" + duty["duty_id"]).encode()).hexdigest()
    return {**duty, "contract": "rootline_command_duty_notice.v1", "scope": key,
        "incident_id": "ROOTLINE-PROVIDER-" + key[:32].upper(), "state": "command_attention"}


def _provider_receipt(identity, incident, receipt):
    if not receipt:
        return {}
    if (not isinstance(receipt, dict) or receipt.get("notification_identity") != identity
            or receipt.get("execution_id") != incident):
        raise ValueError("provider_notification_receipt_binding_invalid")
    payload = receipt.get("provider_notice")
    if (not isinstance(payload, dict) or payload.get("notification_identity") != identity
            or payload.get("incident_id") != incident):
        raise ValueError("provider_notification_payload_binding_invalid")
    return receipt


def recover_provider_notifications(*, notify, now=None, store=rootline_irrigation_execution_store,
        loader=None, receipt_loader=None, clock=None, environ=None):
    """Notify once per episode/severity through existing atomic family delivery."""
    from modules.telemetry.rootline_input_health import input_health_enabled
    if not input_health_enabled(environ):
        return {"success": True, "status": "rootline_provider_notifications_disabled",
            "telegram_sends": 0, "notification_count": 0, "hardware_commands": 0}
    from modules.telemetry.rootline_provider_availability import (
        read_provider_availability, read_notification_receipt, _time, CONTRACT)
    clock = clock or (lambda: datetime.now(timezone.utc))
    now = _time(now or clock())
    current_time = _time(clock())
    if now is None or current_time is None:
        raise ValueError("aware_time_required")
    # Safety may have just recorded a failure after the scheduled evidence cutoff.
    now = max(now, current_time)
    loader = loader or (lambda **kwargs: read_provider_availability(environ=environ, **kwargs))
    receipt_loader = receipt_loader or (lambda identity: read_notification_receipt(identity, environ=environ))
    result = {"success": True, "status": "rootline_provider_notifications_observed",
        "telegram_sends": 0, "notification_count": 0, "hardware_commands": 0}
    remaining_seconds(minimum=5)
    try:
        availability = loader(now=now)
        if not isinstance(availability, dict) or availability.get("contract") != CONTRACT:
            raise ValueError("provider_availability_contract_invalid")
    except Exception:
        # A legacy ledger read failure cannot hide a separately recorded HA duty.
        availability = {"contract": CONTRACT, "status": "unknown", "scopes": []}
        result.update(success=False, status="rootline_provider_availability_unavailable")
    try:
        duties = _provider_duties(store, now)
    except Exception:
        # Failure to read duties must not suppress the known provider outage.
        duties = []
        result.update(success=False, status="rootline_provider_safety_evidence_unavailable")
    from modules.telemetry.rootline_command_acceptance import enabled
    scopes = list(availability.get("scopes") or []) + [_command_notice_scope(duty) for duty in duties
        if duty.get("provider") == "home_assistant" and duty["severity"] != "active_duty"]
    for scope in scopes:
        incident = scope["incident_id"]
        outage_identity = incident + ":unavailable"
        candidates = []
        if scope["state"] == "command_attention":
            suffix = sha256((scope["duty_id"] + "|" + scope["severity"]).encode()).hexdigest()[:24]
            candidates.append(("ProviderSafety", {**scope, "notification_identity": incident + ":safety:" + suffix}))
        elif scope["state"] == "unavailable":
            candidates.append(("ProviderUnavailable", {**scope, "notification_identity": outage_identity,
                "home_assistant_command_mode": enabled(environ)}))
            for duty in duties:
                if duty.get("provider") == "home_assistant":
                    continue
                suffix = sha256((duty["duty_id"] + "|" + duty["severity"]).encode()).hexdigest()[:24]
                candidates.append(("ProviderSafety", {**scope, **duty,
                    "notification_identity": incident + ":safety:" + suffix}))
        elif scope["state"] == "restored":
            # No unsolicited retrospective recovery for an outage never told to
            # this owner. A confirmed outage receipt is the announcement fence.
            prior_outage = _provider_receipt(outage_identity, incident, receipt_loader(outage_identity))
            if prior_outage.get("delivery_confirmed") is True and prior_outage.get("provider_message_id"):
                candidates.append(("ProviderRestored", {**scope,
                    "notification_identity": incident + ":restored"}))
        for state, payload in candidates:
            remaining_seconds(minimum=5)
            identity = payload["notification_identity"]
            prior = _provider_receipt(identity, incident, receipt_loader(identity))
            if prior.get("delivery_confirmed") is True and prior.get("provider_message_id"):
                continue
            if prior.get("delivery_ambiguous") is True:
                result.update(success=False, status="rootline_provider_delivery_ambiguous")
                continue
            # Recheck current canonical state immediately before notification;
            # a later failure invalidates an earlier restoration candidate.
            try:
                if scope.get("provider") == "home_assistant":
                    current = next((_command_notice_scope(duty) for duty in _provider_duties(store, _time(clock()))
                        if duty.get("provider") == "home_assistant" and duty["duty_id"] == scope["duty_id"]
                        and duty["severity"] == scope["severity"]), None)
                else:
                    fresh = loader(now=clock())
                    current = next((item for item in fresh.get("scopes", [])
                        if item.get("scope") == scope["scope"]), None)
            except Exception:
                result.update(success=False, status="rootline_provider_notice_evidence_unavailable")
                continue
            if (not current or current.get("incident_id") != incident
                    or current.get("state") != scope["state"]
                    or (state == "ProviderRestored" and
                        current.get("restoration_event_id") != scope.get("restoration_event_id"))):
                result.update(success=False, status="rootline_provider_notice_superseded")
                continue
            # The first attempted content is immutable across hourly retries.
            if prior.get("provider_notice"):
                saved_payload = prior["provider_notice"]
                if (prior.get("notification_state") != state or any(saved_payload.get(key) != payload.get(key)
                        for key in ("scope", "failure_event_id", "restoration_event_id", "duty_id", "severity"))):
                    raise ValueError("provider_notification_evidence_binding_invalid")
                payload = saved_payload
            proof = str(prior.get("event_id") or "") if prior.get("delivery_definitely_not_sent") is True else ""
            delivery = notify(state, payload, retry_proof_identity=proof)
            confirmed = delivery.get("provider_delivery_confirmed") is True and bool(delivery.get("provider_message_id"))
            not_sent = delivery.get("delivery_definitely_not_sent") is True
            result["telegram_sends"] += int(delivery.get("telegram_sends") or 0)
            if delivery.get("status") == "family_message_cycle_deadline_deferred":
                return {**result, "success": False, "status": "rootline_provider_notifications_deferred"}
            record = {"execution_id": incident, "notification_identity": identity,
                "transition_event_id": scope.get("restoration_event_id") if state == "ProviderRestored" else scope["failure_event_id"],
                "notification_state": state, "provider_notice": payload,
                "delivery_confirmed": confirmed, "delivery_ambiguous": not confirmed and not not_sent,
                "delivery_definitely_not_sent": not_sent,
                "provider_message_id": str(delivery.get("provider_message_id") or "")}
            saved = store("record_notification_delivery", record)
            result["notification_count"] += int(confirmed)
            if not isinstance(saved, dict) or saved.get("success") is not True or not confirmed:
                result.update(success=False, status="rootline_provider_notification_unconfirmed")
    return result


def input_health_text(health, *, language="en"):
    """A compact informational summary, with no device authority or questions."""
    from modules.telemetry.rootline_input_health import CONTRACT
    if not isinstance(health, dict) or health.get("contract") != CONTRACT:
        return ""
    af = str(language).casefold().startswith("af")
    if health.get("status") == "unknown":
        return ("Die jongste weer-, krag- en voorspellingslesings kon nie bevestig word nie."
            if af else "The latest weather, power and forecast inputs could not be verified.")
    lines = []
    for kind, item in (health.get("inputs") or {}).items():
        state = item.get("state")
        if kind == "weather" and state != "available":
            lines.append("Huidige plaasweerlesings is nie beskikbaar nie." if af else
                "Current local weather readings are unavailable.")
        elif kind == "power" and state != "available":
            lines.append("Huidige battery-, sonkrag- en netwerktoestande is nie beskikbaar nie." if af else
                "Current battery, solar and grid conditions are unavailable.")
        elif kind == "forecast":
            day = item.get("operating_date") or ""
            try:
                from datetime import date
                day = date.fromisoformat(day).strftime("%d %b")
            except (ValueError, TypeError):
                day = "onbekende datum" if af else "unknown date"
            if state == "available_fallback":
                lines.append((f"Die voorspelling vir {day} is deur die rugsteunbron beskikbaar." if af else
                    f"The forecast for {day} is available from the backup source."))
            elif state == "failed":
                lines.append((f"Die nagtelike voorspellingsverkryging vir {day} het misluk; ou data is nie vars nie." if af else
                    f"The nightly forecast acquisition for {day} failed; older data is not fresh."))
            elif state == "acquisition_unconfirmed":
                lines.append((f"Die nagtelike voorspelling vir {day} is nog onbevestig." if af else
                    f"The nightly forecast for {day} is unconfirmed."))
            elif state == "pending":
                lines.append((f"Die nagtelike voorspelling vir {day} word nog verkry." if af else
                    f"The nightly forecast for {day} is still being acquired."))
    return " ".join(lines)


def compose_input_notice(state, payload, *, language="en"):
    from modules.telemetry.rootline_input_health import _time
    from modules.oom_sakkie.rootline_activity_presentation import IRRIGATION_URL
    af = str(language).casefold().startswith("af")
    kind = payload["kind"]
    label = ({"weather": "Weerlesings", "power": "Kraglesings", "forecast": "Weervoorspelling"} if af else
        {"weather": "Weather readings", "power": "Power readings", "forecast": "Weather forecast"})[kind]
    recovered = state == "InputRestored"
    proof = payload.get("recovery") if recovered else payload.get("outage")
    observed = _time((proof or {}).get("observed_at") if recovered else payload.get("outage_started_at"))
    if observed is None: raise ValueError("input_notice_time_unproven")
    stamp = observed.astimezone(ZoneInfo("Africa/Johannesburg")).strftime("%d %b %H:%M SAST")
    title = ("herstel" if af else "restored") if recovered else ("vertraag" if af else "delayed")
    lines = [f"<b>{'✅' if recovered else '⚠️'} ROOTLINE · {label} {title}</b>", stamp, ""]
    if recovered:
        lines.append("Vars lesings is weer beskikbaar. ROOTLINE heroorweeg die betrokke werk outomaties." if af else
            "Fresh readings are available again. ROOTLINE will reassess the affected work automatically.")
    elif kind == "forecast":
        from datetime import date
        day = date.fromisoformat(payload["operating_date"]).strftime("%d %b")
        lines.append((f"Die voorspelling vir {day} is nog nie gereed nie." if af else f"The forecast for {day} is not ready."))
        lines.append("Nuwe werk wat hierdie voorspelling benodig, wag." if af else "New work that needs this forecast is waiting.")
        lines.append("Volgende geskeduleerde voorspelling: 23:30 SAST." if af else "Next scheduled forecast update: 23:30 SAST.")
    else:
        lines.append("Vars lesings is tans nie beskikbaar nie." if af else "Fresh readings are currently unavailable.")
        if kind == "power": lines.append("Dit beteken nie noodwendig dat die krag af is nie." if af else "This does not necessarily mean the power is off.")
        lines.append("ROOTLINE kontroleer weer outomaties en behou bestaande afskakelings." if af else
            "ROOTLINE checks again automatically and retains existing scheduled stops.")
    lines += ["", f'<a href="{IRRIGATION_URL}">'+("Plan en status" if af else "Plan and status")+"</a>"]
    return "\n".join(lines)


def _input_receipt(identity, incident, recipient_key, receipt):
    if not receipt:
        return {}
    payload = receipt.get("input_notice") if isinstance(receipt, dict) else None
    if (not isinstance(payload, dict) or receipt.get("notification_identity") != identity
            or receipt.get("execution_id") != incident or payload.get("incident_id") != incident
            or payload.get("notification_identity") != identity or payload.get("recipient_key") != recipient_key
            or receipt.get("notification_state") != ("InputRestored" if ":restored:" in identity else "InputUnavailable")
            or payload.get("contract") != "rootline_input_health.v1"
            or payload.get("kind") not in {"weather", "power", "forecast"}):
        raise ValueError("input_notification_receipt_binding_invalid")
    return receipt


def _input_gap_has_pending_work(*, now, environ=None):
    """Unknown or pending plans stay visible immediately; no planning writes."""
    from modules.telemetry.rootline_water_energy_plan import get_current_water_energy_plan
    import os
    source = os.environ if environ is None else environ
    day = now.astimezone(ZoneInfo("Africa/Johannesburg")).date().isoformat()
    plan, status = get_current_water_energy_plan(day, database_url=source.get("DATABASE_URL"))
    if status >= 400 or plan.get("success") is not True:
        return True
    candidates, auxiliary = plan.get("candidate_tasks"), plan.get("irrigation_auxiliary_tasks")
    from modules.telemetry.rootline_device_registry import IRRIGATION_ZONE_IDS
    if (not isinstance(candidates, list) or not isinstance(auxiliary, list)
            or any(not isinstance(task, dict) for task in candidates + auxiliary)
            or not {"irrigation_"+zone for zone in IRRIGATION_ZONE_IDS}.issubset(
                {task.get("task_id") for task in candidates})):
        return True
    return any(str(task.get("recommendation") or task.get("status") or task.get("zone_decision") or "").casefold() not in {
        "do not run", "do_not_run", "completed", "skipped"} for task in candidates + auxiliary)


def recover_input_notifications(*, notify, recipient, now=None, environ=None,
        reconcile=None, state_loader=None, receipt_loader=None,
        store=rootline_irrigation_execution_store, clock=None, pending_work_loader=None):
    """No independent sender: family delivery owns atomic claims and retries."""
    from modules.telemetry.rootline_input_health import (
        input_health_enabled, reconcile_input_health, read_input_notice_state,
        read_input_notification_receipt, CONTRACT, _time)
    result = {"success": True, "status": "rootline_input_notifications_disabled",
        "telegram_sends": 0, "notification_count": 0, "hardware_commands": 0}
    if not input_health_enabled(environ):
        return result
    user, chat = str(recipient.get("owner_user_id") or ""), str(recipient.get("chat_id") or "")
    if not user or user != chat:
        raise ValueError("input_notification_recipient_invalid")
    language = "af" if str(recipient.get("language")).casefold().startswith("af") else "en"
    recipient_key = sha256((user + "|" + chat).encode()).hexdigest()[:32]
    reconcile = reconcile or reconcile_input_health
    state_loader = state_loader or (lambda kind, **kwargs: read_input_notice_state(kind, environ=environ, **kwargs))
    receipt_loader = receipt_loader or (lambda identity: read_input_notification_receipt(identity, environ=environ))
    clock = clock or (lambda: datetime.now(timezone.utc))
    remaining_seconds(minimum=5)
    health = reconcile(now=now, environ=environ)
    if not isinstance(health, dict) or health.get("contract") != CONTRACT or health.get("status") != "observed":
        raise ValueError("input_health_reconciliation_unproven")
    result["status"] = "rootline_input_notifications_observed"
    for episode in health.get("episodes") or []:
        incident = episode["incident_id"]
        suffix = ":" + recipient_key
        outage_identity = incident + ":unavailable" + suffix
        if episode["status"] == "Open":
            state, identity = "InputUnavailable", outage_identity
        elif episode["status"] == "Resolved":
            outage = _input_receipt(outage_identity, incident, recipient_key, receipt_loader(outage_identity))
            if not (outage.get("delivery_confirmed") is True and outage.get("provider_message_id")):
                continue
            state, identity = "InputRestored", incident + ":restored" + suffix
        else:
            continue
        remaining_seconds(minimum=5)
        prior = _input_receipt(identity, incident, recipient_key, receipt_loader(identity))
        if prior.get("delivery_confirmed") is True and prior.get("provider_message_id"):
            continue
        if prior.get("delivery_ambiguous") is True:
            result.update(success=False, status="rootline_input_delivery_ambiguous")
            continue
        if state == "InputUnavailable" and episode["kind"] in {"power", "weather"} and not prior:
            started = _time(episode.get("outage_started_at"))
            current_time = _time(clock())
            if started is not None and current_time is not None and 0 <= (current_time-started).total_seconds() < 300:
                # Active/unknown work is reported immediately; only idle gaps are quiet.
                try:
                    active = [store("load_active", None), store("load_active_borehole", None)]
                    auxiliaries = store("load_active_auxiliaries", None)
                    idle = all(row is None for row in active) and auxiliaries == []
                    if idle:
                        idle = not (pending_work_loader or _input_gap_has_pending_work)(now=current_time, environ=environ)
                except Exception:
                    idle = False
                if idle:
                    continue
        latest = state_loader(episode["kind"], now=clock())
        current, latest_episode = latest.get("input") or {}, latest.get("episode") or {}
        healthy = current.get("state") in {"available", "available_primary", "available_fallback"}
        if (latest_episode.get("incident_id") != incident or latest_episode.get("status") != episode["status"]
                or (state == "InputRestored" and (not healthy or latest_episode.get("recovery") != episode.get("recovery")))
                or (state == "InputUnavailable" and (healthy or not current.get("notify")))
                or (episode["kind"] == "forecast" and state == "InputUnavailable"
                    and current.get("operating_date") != episode.get("operating_date"))):
            result.update(success=False, status="rootline_input_notice_superseded")
            continue
        payload = {**episode, "notification_identity": identity, "recipient_key": recipient_key,
            "recipient_language": language}
        if prior.get("input_notice"):
            saved = prior["input_notice"]
            if (prior.get("notification_state") != state or any(saved.get(key) != payload.get(key) for key in (
                    "kind", "source_id", "outage", "recovery", "recipient_language"))):
                raise ValueError("input_notification_content_conflict")
            payload = saved
        proof = str(prior.get("event_id") or "") if prior.get("delivery_definitely_not_sent") is True else ""
        delivery = notify(state, payload, retry_proof_identity=proof)
        result["telegram_sends"] += int(delivery.get("telegram_sends") or 0)
        if delivery.get("status") == "family_message_cycle_deadline_deferred":
            return {**result, "success": False, "status": "rootline_input_notifications_deferred"}
        confirmed = delivery.get("provider_delivery_confirmed") is True and bool(delivery.get("provider_message_id"))
        unsent = delivery.get("delivery_definitely_not_sent") is True
        saved = store("record_notification_delivery", {
            "execution_id": incident, "notification_identity": identity,
            "transition_event_id": identity, "notification_state": state, "input_notice": payload,
            "delivery_confirmed": confirmed, "delivery_ambiguous": not confirmed and not unsent,
            "delivery_definitely_not_sent": unsent, "provider_message_id": str(delivery.get("provider_message_id") or "")})
        result["notification_count"] += int(confirmed)
        if not isinstance(saved, dict) or saved.get("success") is not True or not confirmed:
            result.update(success=False, status="rootline_input_notification_unconfirmed")
    return result


def compose_controller_notice(state, payload, *, language="en"):
    """Reachability only; recovery does not confirm a relay or resume a run."""
    import html
    af = str(language).casefold().startswith("af")
    label = html.escape(str(payload.get("controller_label") or "Controller"))
    seconds = max(0, int(payload.get("recovery_duration_seconds") or 0))
    duration = (f"{seconds // 3600} h {(seconds % 3600) // 60} min" if seconds >= 3600
        else f"{max(1, seconds // 60)} min")
    if state == "ControllerRecovered":
        return (f"🟢 <b>ROOTLINE · Verbinding herstel</b>\n{label}\nVanlyn vir {duration}. ROOTLINE kontroleer die uitsette weer." if af else
            f"🟢 <b>ROOTLINE · Connection restored</b>\n{label}\nOffline for {duration}. ROOTLINE rechecks the outputs.")
    return (f"📡 <b>ROOTLINE · Beheerder vanlyn</b>\n{label}\nUitsettoestand onbekend. Nuwe beginaksies op hierdie beheerder wag; AF-pogings gaan voort." if af else
        f"📡 <b>ROOTLINE · Controller offline</b>\n{label}\nOutput state unknown. New starts on this controller wait; OFF attempts continue.")
