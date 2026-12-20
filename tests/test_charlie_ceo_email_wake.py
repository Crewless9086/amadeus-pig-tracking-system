"""Committed Gmail cycles wake CEO coordination without replaying mail."""
import sys
import types

import pytest
from modules.charlie import email_runtime


def _cycle(monkeypatch, *, enabled=True, wake_mode="ok", finish_error=False, logger_error=False):
    seen = []
    page = {"checkpoint": {}, "coverage": {}, "threads": [], "held": [], "deferred": []}
    coverage = {"scope_complete": False, "pending_threads": 0}
    def finish(*args, **kwargs):
        seen.append(("finish", kwargs))
        if finish_error:
            raise email_runtime.GmailError("gmail_cycle_lease_lost")
        return coverage
    fake_store = types.SimpleNamespace(
        claim_cycle=lambda *a, **k: {"lease_id": "lease", "refresh_ciphertext": "synthetic", "checkpoint": {}},
        finish_page=lambda *a, **k: seen.append(("page", None)),
        pending_threads=lambda *a, **k: (),
        finish_cycle=finish)
    def wake(binding, **kwargs):
        seen.append(("wake", (binding, kwargs)))
        if wake_mode == "raises":
            raise RuntimeError("synthetic wake unavailable")
        return ({"success": wake_mode == "ok"}, 200 if wake_mode == "ok" else 503)
    fake_executive = types.ModuleType("modules.charlie.executive_store")
    fake_executive.request_ceo_wake = wake
    monkeypatch.setitem(sys.modules, "modules.charlie.executive_store", fake_executive)
    monkeypatch.setattr(email_runtime, "store", fake_store)
    if logger_error:
        def log_failure(*args, **kwargs):
            raise RuntimeError("synthetic log handler unavailable")
        monkeypatch.setattr(email_runtime, "logging", types.SimpleNamespace(getLogger=lambda *a: types.SimpleNamespace(warning=log_failure)))
    monkeypatch.setattr(email_runtime, "oauth_config", lambda source: object())
    monkeypatch.setattr(email_runtime, "configured_binding", lambda source: "OWNER-SYNTHETIC")
    monkeypatch.setattr(email_runtime, "refresh_access", lambda *a, **k: ("synthetic", None))
    monkeypatch.setattr(email_runtime, "GmailClient", lambda *a, **k: types.SimpleNamespace(profile=lambda: {}))
    monkeypatch.setattr(email_runtime, "new_checkpoint", lambda *a: {})
    monkeypatch.setattr(email_runtime, "read_page", lambda *a: page)
    env = {"CHARLIE_EMAIL_ENABLED": "1"}
    if enabled:
        env["CHARLIE_CEO_WORKER_ENABLED"] = "1"
    return email_runtime.reconcile_email(environ=env, db={}), seen, coverage


def test_wake_only_after_committed_cycle_with_exact_binding(monkeypatch):
    result, seen, coverage = _cycle(monkeypatch)
    assert [row[0] for row in seen] == ["page", "finish", "wake"]
    assert seen[-1][1] == ("OWNER-SYNTHETIC", {"reason": "source_changed"})
    assert result == {"success": True, "status": "email_cycle_retained", "assessed": [],
        "held": [], "coverage": coverage, "mailbox_write_count": 0}


def test_disabled_ceo_does_not_wake(monkeypatch):
    result, seen, _ = _cycle(monkeypatch, enabled=False)
    assert result["success"] is True
    assert [row[0] for row in seen] == ["page", "finish"]


@pytest.mark.parametrize("mode", ["raises", "denied"])
def test_unknown_or_denied_wake_never_replays_or_fails_committed_cycle(monkeypatch, mode):
    result, seen, _ = _cycle(monkeypatch, wake_mode=mode)
    assert result["success"] is True
    assert [row[0] for row in seen] == ["page", "finish", "wake"]


def test_failed_cycle_does_not_wake(monkeypatch):
    result, seen, _ = _cycle(monkeypatch, finish_error=True)
    assert result["success"] is False
    assert not any(row[0] == "wake" for row in seen)


@pytest.mark.parametrize("mode", ["denied", "raises"])
def test_log_handler_failure_cannot_change_committed_mail_custody(monkeypatch, mode):
    result, seen, coverage = _cycle(monkeypatch, wake_mode=mode, logger_error=True)
    assert result == {"success": True, "status": "email_cycle_retained", "assessed": [],
        "held": [], "coverage": coverage, "mailbox_write_count": 0}
    assert [row[0] for row in seen] == ["page", "finish", "wake"]
