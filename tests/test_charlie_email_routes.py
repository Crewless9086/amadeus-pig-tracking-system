import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet
from flask import Flask

from modules.auth.owner_access import configure_owner_access, set_owner_session
from modules.charlie import email_routes
from modules.charlie.gmail_client import CALLBACK_PATH, MAILBOX, SCOPE, GmailError


@pytest.fixture
def app(monkeypatch):
    env = {"OWNER_ACCESS_ENABLED": "1", "OWNER_ACCESS_ALLOW_LOCAL_DEV": "0",
        "OWNER_ADMIN_TOKEN": "synthetic-admin-token-" * 3,
        "OWNER_READ_TOKEN": "synthetic-read-token-" * 3,
        "OWNER_SESSION_SECRET": "synthetic-session-secret-" * 3,
        "CHARLIE_GMAIL_CLIENT_ID": "synthetic.apps.googleusercontent.com",
        "CHARLIE_GMAIL_CLIENT_SECRET": "synthetic-client-secret",
        "CHARLIE_GMAIL_REDIRECT_URI": "https://example.com" + CALLBACK_PATH,
        "CHARLIE_GMAIL_ENCRYPTION_KEY": Fernet.generate_key().decode()}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    app = Flask(__name__)
    configure_owner_access(app)
    app.register_blueprint(email_routes.email_bp, url_prefix="/api")
    @app.post("/test-only-login/<role>")
    def login(role):
        set_owner_session(role)
        return "ok"
    return app


def test_real_strict_guard_denies_anonymous_and_read_only_owner(app, monkeypatch):
    touched = []
    monkeypatch.setattr(email_routes, "store_authorization", lambda *_a: touched.append(True))
    client = app.test_client()
    for role in (None, "read"):
        if role:
            client.post("/test-only-login/" + role, base_url="https://example.com")
        assert client.get("/api/charlie/private/gmail/connect", base_url="https://example.com").status_code == 403
        assert client.post("/api/charlie/private/gmail/start", base_url="https://example.com").status_code == 403
        assert client.get(CALLBACK_PATH + "?state=x&code=x", base_url="https://example.com").status_code == 403
    assert touched == []


def test_start_checks_origin_and_real_session_then_callback_uses_same_digest(app, monkeypatch):
    seen = {}
    monkeypatch.setattr(email_routes, "configured_binding", lambda: "OWNER")
    def record(binding, digest, config, pending):
        seen.update(binding=binding, digest=digest, config=config, pending=pending)
    monkeypatch.setattr(email_routes, "store_authorization", record)
    client = app.test_client()
    client.post("/test-only-login/admin", base_url="https://example.com")
    for origin in (None, "https://evil.example", "null"):
        response = client.post("/api/charlie/private/gmail/start", base_url="https://example.com",
                               headers={"Origin": origin} if origin else {})
        assert response.status_code == 403
    response = client.post("/api/charlie/private/gmail/start", base_url="https://example.com",
                           headers={"Origin": "https://example.com"})
    assert response.status_code == 303
    query = parse_qs(urlsplit(response.location).query)
    assert query["scope"] == [SCOPE]
    assert seen["pending"]["state_sha256"] == hashlib.sha256(query["state"][0].encode()).hexdigest()
    def consume(state, digest, config):
        assert state == query["state"][0] and digest == seen["digest"] and config == seen["config"]
        return "OWNER", seen["pending"]["verifier_ciphertext"]
    monkeypatch.setattr(email_routes, "consume_authorization", consume)
    monkeypatch.setattr(email_routes, "exchange_code", lambda *_: {"mailbox": MAILBOX, "scope": SCOPE,
        "refresh_ciphertext": "SYNTHETIC-CIPHERTEXT"})
    saved = []
    monkeypatch.setattr(email_routes, "save_connection", lambda *args: saved.append(args))
    response = client.get(CALLBACK_PATH + "?state=" + query["state"][0] + "&code=SECRET-CODE",
                          base_url="https://example.com")
    assert response.status_code == 200 and len(saved) == 1
    assert b"SECRET-CODE" not in response.data and b"CIPHERTEXT" not in response.data
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'none'; form-action 'self'; frame-ancestors 'none'")


def test_callback_denial_or_wrong_session_never_exchanges(app, monkeypatch):
    client = app.test_client()
    client.post("/test-only-login/admin", base_url="https://example.com")
    calls = []
    monkeypatch.setattr(email_routes, "exchange_code", lambda *_a: calls.append(True))
    response = client.get(CALLBACK_PATH + "?state=unknown&code=SECRET-CODE", base_url="https://example.com")
    assert response.status_code == 409 and not calls
    assert b"SECRET-CODE" not in response.data
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'none'; form-action 'self'; frame-ancestors 'none'")


def test_google_information_and_limited_use_notice_are_public_without_credentials(app, monkeypatch):
    def forbidden():
        raise AssertionError("Public information must not load OAuth credentials")
    monkeypatch.setattr(email_routes, "oauth_config", forbidden)
    client = app.test_client()
    home = client.get("/api/charlie/email", base_url="https://example.com")
    notice = client.get("/api/charlie/email/privacy", base_url="https://example.com")
    assert home.status_code == notice.status_code == 200
    assert b"/api/charlie/email/privacy" in home.data
    assert b"Limited Use" in notice.data and b"OpenAI API" in notice.data
    assert b"workspace-api-user-data-developer-policy" in notice.data
    assert b"synthetic-client-secret" not in notice.data


def test_connect_form_referrer_policy_is_same_origin_only(app):
    client = app.test_client()
    client.post("/test-only-login/admin", base_url="https://example.com")
    response = client.get("/api/charlie/private/gmail/connect", base_url="https://example.com")
    assert response.status_code == 200
    assert response.headers["Referrer-Policy"] == "same-origin"
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'none'; form-action 'self' https://accounts.google.com; frame-ancestors 'none'")
    assert response.headers["Cache-Control"] == "no-store"
    for route in ("/api/charlie/email", "/api/charlie/email/privacy"):
        response = client.get(route, base_url="https://example.com")
        assert response.status_code == 200
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert response.headers["Content-Security-Policy"] == (
            "default-src 'none'; form-action 'self'; frame-ancestors 'none'")
