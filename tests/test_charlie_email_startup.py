"""Opt-in email lifecycle must never break the existing farm application startup."""
from modules.charlie import email_runtime


def test_default_off_and_non_render_do_not_access_credentials_or_start_thread(monkeypatch):
    touched = []
    monkeypatch.setattr(email_runtime, "oauth_config", lambda: touched.append(True))
    for key in ("CHARLIE_EMAIL_ENABLED", "RENDER", "RENDER_SERVICE_ID", "RENDER_INSTANCE_ID"):
        monkeypatch.delenv(key, raising=False)
    assert email_runtime.start_email_runtime() is False
    monkeypatch.setenv("CHARLIE_EMAIL_ENABLED", "1")
    assert email_runtime.start_email_runtime() is False
    assert touched == []


def test_missing_email_configuration_is_contained_before_thread_creation(monkeypatch):
    from modules.charlie.gmail_client import GmailError
    for key, value in {"CHARLIE_EMAIL_ENABLED":"1", "RENDER":"true", "RENDER_SERVICE_ID":"synthetic", "RENDER_INSTANCE_ID":"synthetic"}.items():
        monkeypatch.setenv(key, value)
    def missing(): raise GmailError("gmail_config_missing")
    monkeypatch.setattr(email_runtime, "oauth_config", missing)
    monkeypatch.setattr(email_runtime, "Thread", lambda **_: (_ for _ in ()).throw(AssertionError("must not start")))
    assert email_runtime.start_email_runtime() is False
