"""Existing owner session -> hosted OAuth callback; no pasted return URLs or tokens."""

import hashlib
import json
import secrets
from urllib.parse import urlsplit

from flask import Blueprint, Response, redirect, request, session

from modules.auth.owner_access import SESSION_KEY, require_strict_owner_admin_access
from modules.charlie.email_runtime import configured_binding, oauth_config
from modules.charlie.email_store import consume_authorization, save_connection, store_authorization
from modules.charlie.gmail_client import GmailError, begin_authorization, exchange_code

email_bp = Blueprint("charlie_email", __name__)


def _session_digest(*, create=False):
    if create and not session.get("charlie_gmail_session_nonce"):
        session["charlie_gmail_session_nonce"] = secrets.token_urlsafe(32)
    nonce, auth = session.get("charlie_gmail_session_nonce"), session.get(SESSION_KEY)
    if not nonce or not isinstance(auth, dict):
        raise GmailError("gmail_owner_session_required")
    return hashlib.sha256(json.dumps([auth, nonce], sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _page(text, status=200):
    html = ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>CHARLIE Gmail</title></head><body><main>" + text + "</main></body></html>")
    response = Response(html, status=status, content_type="text/html; charset=utf-8")
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'"})
    return response


@email_bp.get("/charlie/email")
def public_email_information():
    return _page("<h1>CHARLIE private email Admin</h1>"
        "<p>CHARLIE is Charl's private executive assistant. This integration reads the "
        "owner-authorized Gmail account to identify attention items and waiting replies. "
        "It retains private work and reports through the owner's private CHARLIE channel.</p>"
        "<p>This phase does not send or draft mail, change labels, mark messages read, archive or delete mail.</p>"
        "<p><a href='/api/charlie/email/privacy'>Data handling and privacy</a></p>"
        "<p><a href='/api/charlie/private/gmail/connect'>Owner connection page</a></p>")


@email_bp.get("/charlie/email/privacy")
def email_privacy():
    return _page("<h1>CHARLIE Gmail data handling</h1>"
        "<p>This notice covers the native hosted Gmail Admin connector. Older separately authorized "
        "clients retain their own permissions and operation; this connector does not operate them.</p>"
        "<p>This is a private, owner-operated assistant. This connector requests read-only Gmail access. "
        "Message and thread identifiers, relevant email text, sender details and attachment metadata "
        "are processed to identify obligations, waiting replies and important information. "
        "Attachments and links are not automatically opened.</p>"
        "<p>Relevant thread content is passed to the configured OpenAI API for analysis under the "
        "existing budget. CHARLIE does not run model-training or fine-tuning jobs. "
        "The model provider's processing and retention controls apply separately; "
        "<a href='https://developers.openai.com/api/docs/guides/your-data'>read its data controls</a>.</p>"
        "<p>Private source references, findings, work items, evidence and delivery records are retained "
        "in the application's existing Supabase database, hosted with the existing Render application. "
        "Gmail refresh tokens are encrypted server-side. Credentials are not placed in Telegram messages "
        "or model prompts. Findings are reported only through the configured owner's private interface. "
        "This integration does not sell email data or use it for advertising.</p>"
        "<p>The owner can revoke Google access in Google Account connected apps. Revocation stops new "
        "mail access; it does not itself erase previously retained work and evidence. The owner can "
        "request review or removal of those retained records through CHARLIE's existing owner/operator path.</p>"
        "<p>Sending, Gmail drafts, marking read, labels, archive, deletion, filters, calendar and contact "
        "changes are outside this phase. Broader functions require a separately agreed scope.</p>"
        "<p>CHARLIE's use of information received from Google Workspace scopes will adhere to the "
        "<a href='https://developers.google.com/workspace/workspace-api-user-data-developer-policy'>"
        "Google Workspace User Data and Developer Policy</a>, including its Limited Use requirements. "
        "Email content and derived findings are used only to provide the owner's private Admin features, "
        "not to train or improve general-purpose models.</p>")


@email_bp.get("/charlie/private/gmail/connect")
def connect_page():
    denied = require_strict_owner_admin_access()
    if denied:
        return denied
    response = _page("<h1>Connect CHARLIE Gmail</h1><p>charlnieuwendyk@gmail.com only. "
        "Read email and retain private Admin findings. No sending or mailbox changes.</p>"
        "<form method='post' action='/api/charlie/private/gmail/start'>"
        "<button>Continue to Google</button></form>")
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; form-action 'self' https://accounts.google.com; frame-ancestors 'none'")
    return response


@email_bp.post("/charlie/private/gmail/start")
def start_authorization():
    denied = require_strict_owner_admin_access()
    if denied:
        return denied
    try:
        config = oauth_config()
        parsed = urlsplit(config.redirect_uri)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if request.headers.get("Origin") != origin:
            return _page("Open the Gmail connection page from the authenticated CHARLIE site.", 403)
        pending = begin_authorization(config)
        store_authorization(configured_binding(), _session_digest(create=True), config, pending)
        response = redirect(pending["authorization_url"], code=303)
        response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        return response
    except GmailError:
        return _page("Gmail connection is not ready. No mailbox changes were made.", 503)


@email_bp.get("/charlie/private/gmail/callback")
def authorization_callback():
    denied = require_strict_owner_admin_access()
    if denied:
        return denied
    try:
        config = oauth_config()
        # Consume before exchange. A partial result is never blindly replayed.
        binding, verifier = consume_authorization(request.args.get("state"), _session_digest(), config)
        if binding != configured_binding() or request.args.get("error"):
            raise GmailError("gmail_authorization_not_completed")
        grant = exchange_code(config, request.args.get("code"), verifier)
        save_connection(binding, config, grant)
        return _page("<h1>Gmail connected</h1><p>CHARLIE has read-only access to "
            "charlnieuwendyk@gmail.com. You can close this tab. Access renewal is automatic; "
            "Google may still require consent after revocation or an account security change.</p>")
    except GmailError:
        return _page("The connection could not be confirmed. No mailbox changes were made. "
                     "Return to CHARLIE's connection page if a new Google consent is needed.", 409)
