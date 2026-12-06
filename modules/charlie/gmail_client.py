"""One-account, read-only Gmail transport. Credentials never enter result packets."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from cryptography.fernet import Fernet

MAILBOX = "charlnieuwendyk@gmail.com"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CALLBACK_PATH = "/api/charlie/private/gmail/callback"
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")


class GmailError(Exception):
    """Fixed error codes only; provider bodies can contain credentials or mail."""

    def __init__(self, code, *, status=None):
        super().__init__(code)
        self.code, self.status = code, status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _json_request(url, *, access_token=None, form=None, http_open=None):
    headers = {"Accept": "application/json"}
    data = None
    if access_token:
        headers["Authorization"] = "Bearer " + access_token
    if form is not None:
        data = urllib.parse.urlencode(form).encode("ascii")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if form is not None else "GET")
    try:
        opener = http_open or urllib.request.build_opener(_NoRedirect()).open
        with opener(request, timeout=15) as response:
            if not 200 <= response.status < 300:
                raise GmailError("google_response_failed", status=response.status)
            raw = response.read(8_000_001)
        if len(raw) > 8_000_000:
            raise GmailError("google_response_too_large")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise GmailError("google_response_invalid")
        return result
    except urllib.error.HTTPError as exc:
        # invalid_grant is an actionable connector state, never a retry loop.
        if form is not None and exc.code == 400:
            try:
                code = json.loads(exc.read(4096)).get("error")
            except (ValueError, AttributeError):
                code = None
            if code == "invalid_grant":
                raise GmailError("google_reconnect_required", status=400) from None
        raise GmailError("google_http_error", status=exc.code) from None
    except (OSError, ValueError) as exc:
        raise GmailError("google_transport_or_json_failed") from None


@dataclass(frozen=True)
class OAuthConfig:
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    encryption_key: str = field(repr=False)

    def __post_init__(self):
        parsed = urllib.parse.urlsplit(self.redirect_uri)
        if (not self.client_id.endswith(".apps.googleusercontent.com") or not self.client_secret
                or parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.port not in (None, 443)
                or parsed.path != CALLBACK_PATH or parsed.query or parsed.fragment):
            raise GmailError("gmail_configuration_invalid")
        try:
            Fernet(self.encryption_key.encode("ascii"))
        except (ValueError, UnicodeError):
            raise GmailError("gmail_encryption_key_invalid") from None


def seal_secret(config, value):
    return Fernet(config.encryption_key.encode("ascii")).encrypt(value.encode("utf-8")).decode("ascii")


def open_secret(config, value):
    from cryptography.fernet import InvalidToken
    try:
        return Fernet(config.encryption_key.encode("ascii")).decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError):
        raise GmailError("gmail_secret_unavailable") from None


def begin_authorization(config):
    """Caller persists state digest + encrypted verifier, bound to its owner session."""
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    query = urllib.parse.urlencode({
        "client_id": config.client_id, "redirect_uri": config.redirect_uri,
        "response_type": "code", "scope": SCOPE, "access_type": "offline",
        "prompt": "consent", "state": state, "login_hint": MAILBOX,
        "code_challenge": challenge, "code_challenge_method": "S256",
        # Do not silently include the older broad Hermes grant in this connector.
        "include_granted_scopes": "false",
    })
    return {"authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?" + query,
            "state_sha256": hashlib.sha256(state.encode("ascii")).hexdigest(),
            "verifier_ciphertext": seal_secret(config, verifier)}


def exchange_code(config, code, verifier_ciphertext, *, http_open=None):
    if not isinstance(code, str) or not 1 <= len(code) <= 4096:
        raise GmailError("google_code_invalid")
    result = _json_request(TOKEN_URL, form={
        "client_id": config.client_id, "client_secret": config.client_secret,
        "code": code, "code_verifier": open_secret(config, verifier_ciphertext),
        "grant_type": "authorization_code", "redirect_uri": config.redirect_uri,
    }, http_open=http_open)
    _validate_token(result, require_refresh=True)
    client = GmailClient(result["access_token"], http_open=http_open)
    profile = client.profile()
    return {"refresh_ciphertext": seal_secret(config, result["refresh_token"]),
            "mailbox": profile["emailAddress"], "history_id": profile["historyId"],
            "scope": SCOPE}


def refresh_access(config, refresh_ciphertext, *, http_open=None):
    result = _json_request(TOKEN_URL, form={
        "client_id": config.client_id, "client_secret": config.client_secret,
        "refresh_token": open_secret(config, refresh_ciphertext), "grant_type": "refresh_token",
    }, http_open=http_open)
    _validate_token(result, require_refresh=False)
    return result["access_token"], (seal_secret(config, result["refresh_token"])
                                  if result.get("refresh_token") else None)


def _validate_token(result, *, require_refresh):
    scopes = result.get("scope")
    scope_ok = (scopes is None and not require_refresh) or (isinstance(scopes, str) and set(scopes.split()) == {SCOPE})
    if (str(result.get("token_type") or "").lower() != "bearer"
            or not isinstance(result.get("access_token"), str) or not result["access_token"]
            or (require_refresh and not result.get("refresh_token"))
            or ("refresh_token" in result and (not isinstance(result["refresh_token"], str) or not result["refresh_token"]))
            or not scope_ok):
        raise GmailError("google_readonly_offline_grant_required")


class GmailClient:
    """No arbitrary URL/method API: this object cannot send or modify Gmail."""

    def __init__(self, access_token, *, http_open=None):
        self._access_token, self._http_open = access_token, http_open

    def _get(self, path, **params):
        url = "https://gmail.googleapis.com/gmail/v1/users/me/" + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return _json_request(url, access_token=self._access_token, http_open=self._http_open)

    def profile(self):
        result = self._get("profile")
        if (str(result.get("emailAddress") or "").casefold() != MAILBOX
                or not str(result.get("historyId") or "").isdigit()):
            raise GmailError("gmail_mailbox_identity_mismatch")
        return result

    def initial_page(self, query, page_token=None):
        if not isinstance(query, str) or len(query) > 300:
            raise GmailError("gmail_query_invalid")
        return self._get("messages", q=query, maxResults=5, pageToken=page_token)

    def history_page(self, history_id, page_token=None):
        if not str(history_id).isdigit():
            raise GmailError("gmail_history_identity_invalid")
        try:
            return self._get("history", startHistoryId=history_id, maxResults=5, pageToken=page_token)
        except GmailError as exc:
            if exc.status == 404:
                raise GmailError("gmail_history_resync_required", status=404) from None
            raise

    def thread(self, thread_id):
        if not _ID.fullmatch(str(thread_id)):
            raise GmailError("gmail_thread_identity_invalid")
        result = self._get("threads/" + thread_id, format="full")
        if (result.get("id") != thread_id or not isinstance(result.get("messages"), list)
                or any(m.get("threadId") != thread_id or not _ID.fullmatch(str(m.get("id")))
                       for m in result["messages"] if isinstance(m, dict))
                or any(not isinstance(m, dict) for m in result["messages"])):
            raise GmailError("gmail_thread_identity_mismatch")
        return result

    def message_thread_id(self, message_id):
        if not _ID.fullmatch(str(message_id)):
            raise GmailError("gmail_message_identity_invalid")
        result = self._get("messages/" + message_id, format="minimal")
        if result.get("id") != message_id or not _ID.fullmatch(str(result.get("threadId"))):
            raise GmailError("gmail_message_identity_mismatch")
        return result["threadId"]
