import io
import json
import urllib.error
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet

from modules.charlie.gmail_client import (
    CALLBACK_PATH, MAILBOX, SCOPE, GmailClient, GmailError, OAuthConfig,
    begin_authorization, exchange_code, open_secret, refresh_access, seal_secret,
)


class Response:
    status = 200

    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def read(self, _size=-1):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass


@pytest.fixture
def config():
    return OAuthConfig("example.apps.googleusercontent.com", "private-client-secret",
                       "https://example.com" + CALLBACK_PATH, Fernet.generate_key().decode())


def token(**overrides):
    return {"access_token": "private-access-token", "refresh_token": "private-refresh-token",
            "token_type": "Bearer", "scope": SCOPE, **overrides}


def test_offline_pkce_scope_state_and_secret_custody(config):
    first, second = begin_authorization(config), begin_authorization(config)
    q = parse_qs(urlsplit(first["authorization_url"]).query)
    assert q["scope"] == [SCOPE]
    assert q["access_type"] == ["offline"]
    assert q["include_granted_scopes"] == ["false"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["login_hint"] == [MAILBOX]
    assert first["state_sha256"] != second["state_sha256"]
    verifier = open_secret(config, first["verifier_ciphertext"])
    assert verifier not in json.dumps(first)
    assert config.client_secret not in repr(config)
    assert config.encryption_key not in repr(config)


@pytest.mark.parametrize("uri", ["http://example.com" + CALLBACK_PATH,
    "https://example.com/other", "https://user@example.com" + CALLBACK_PATH,
    "https://example.com:123" + CALLBACK_PATH, "https://example.com" + CALLBACK_PATH + "?a=b"])
def test_redirect_configuration_is_exact(config, uri):
    with pytest.raises(GmailError, match="configuration_invalid"):
        OAuthConfig(config.client_id, config.client_secret, uri, config.encryption_key)


def test_exchange_checks_actual_mailbox_and_persists_only_encrypted_refresh(config):
    calls = []

    def http(request, timeout):
        calls.append((request, timeout))
        return Response(token() if request.method == "POST" else
                        {"emailAddress": MAILBOX, "historyId": "123"})

    result = exchange_code(config, "single-use-code", seal_secret(config, "verifier"), http_open=http)
    assert result["mailbox"] == MAILBOX
    assert "private-refresh-token" not in json.dumps(result)
    assert open_secret(config, result["refresh_ciphertext"]) == "private-refresh-token"
    assert calls[0][0].full_url == "https://oauth2.googleapis.com/token"
    assert parse_qs(calls[0][0].data.decode())["code_verifier"] == ["verifier"]
    assert calls[1][0].method == "GET"
    assert calls[1][0].full_url == "https://gmail.googleapis.com/gmail/v1/users/me/profile"


@pytest.mark.parametrize("overrides", [{"scope": SCOPE + " https://mail.google.com/"},
    {"scope": ""}, {"refresh_token": ""}, {"token_type": "MAC"}, {"access_token": ""}])
def test_no_broad_or_nonoffline_grant(config, overrides):
    with pytest.raises(GmailError, match="readonly_offline_grant_required"):
        exchange_code(config, "code", seal_secret(config, "v"),
                      http_open=lambda *_a, **_k: Response(token(**overrides)))


def test_other_account_is_refused_even_if_login_hint_ignored(config):
    def http(request, **_):
        return Response(token() if request.method == "POST" else
                        {"emailAddress": "someone@gmail.com", "historyId": "123"})
    with pytest.raises(GmailError, match="mailbox_identity_mismatch"):
        exchange_code(config, "code", seal_secret(config, "v"), http_open=http)


def test_refresh_rotation_and_nonrotating_refresh(config):
    for rotated in (True, False):
        reply = token()
        if not rotated:
            del reply["refresh_token"]
        access, encrypted = refresh_access(config, seal_secret(config, "old"),
            http_open=lambda *_a, **_k: Response(reply))
        assert access == "private-access-token"
        assert bool(encrypted) == rotated
        if rotated:
            assert open_secret(config, encrypted) == "private-refresh-token"


def test_refresh_may_omit_unchanged_scope_but_must_not_expand_it(config):
    reply = token()
    del reply["scope"]
    assert refresh_access(config, seal_secret(config, "old"), http_open=lambda *_a, **_k: Response(reply))[0] == reply["access_token"]
    reply["scope"] = SCOPE + " https://mail.google.com/"
    with pytest.raises(GmailError, match="readonly_offline_grant_required"):
        refresh_access(config, seal_secret(config, "old"), http_open=lambda *_a, **_k: Response(reply))


def test_revocation_is_actionable_not_secret_or_blind_retry(config):
    calls = []
    def http(request, **_):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 400, "private body", {},
                                     io.BytesIO(b'{"error":"invalid_grant"}'))
    with pytest.raises(GmailError, match="google_reconnect_required") as error:
        refresh_access(config, seal_secret(config, "refresh"), http_open=http)
    assert len(calls) == 1
    assert "private" not in str(error.value)


def test_readonly_paths_pagination_and_identity_validation():
    calls = []
    def http(request, timeout):
        calls.append(request)
        if "/threads/" in request.full_url:
            return Response({"id": "thread1", "messages": [{"id": "msg1", "threadId": "thread1"}]})
        return Response({"messages": [], "nextPageToken": "page+2"})
    client = GmailClient("access", http_open=http)
    assert client.initial_page("in:inbox", "page+1")["nextPageToken"] == "page+2"
    client.history_page("123", "page+2")
    client.thread("thread1")
    assert all(r.method == "GET" for r in calls)
    assert parse_qs(urlsplit(calls[0].full_url).query)["pageToken"] == ["page+1"]
    assert parse_qs(urlsplit(calls[1].full_url).query)["startHistoryId"] == ["123"]
    assert not hasattr(client, "send") and not hasattr(client, "modify")
    for invalid in ("../profile", "x?format=raw", "x/y", ""):
        with pytest.raises(GmailError, match="identity_invalid"):
            client.thread(invalid)


def test_expired_history_is_resync_not_false_completion():
    def http(request, **_):
        raise urllib.error.HTTPError(request.full_url, 404, "", {}, io.BytesIO(b"{}"))
    with pytest.raises(GmailError, match="history_resync_required"):
        GmailClient("access", http_open=http).history_page("123")


def test_wrong_thread_and_corrupt_ciphertext(config):
    with pytest.raises(GmailError, match="thread_identity_mismatch"):
        GmailClient("access", http_open=lambda *_a, **_k: Response(
            {"id": "t", "messages": [{"id": "m", "threadId": "other"}]})).thread("t")
    with pytest.raises(GmailError, match="secret_unavailable"):
        open_secret(config, "not-ciphertext")
