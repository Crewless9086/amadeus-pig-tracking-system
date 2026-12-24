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


def _run_synthetic_scheduled_ticks(monkeypatch, outcomes, *, hour=9):
    """Run the real scheduled target; no thread, provider or DB call escapes.

    The recorded queue calls prove scheduling decisions only. Persistence,
    delivery receipts and restart deduplication belong to the DB-owning tests.
    """
    from datetime import datetime as FixtureDateTime

    outcomes = list(outcomes)
    assert outcomes
    descriptors = [
        {"work_item_id": f"AWI-{number:020X}",
         "source_sha256": f"{number:064x}", "version": f"{number:012X}"}
        for number in range(1, 6)
    ]
    brief = {"success": True, "status": "email_admin_brief_ready",
             "summary": "EMAIL DIGEST\nSynthetic retained work; not freshness proof.",
             "email_items": descriptors,
             "last_completed_at": "2026-01-01T00:00:00+00:00",
             "coverage": {"scope_complete": False,
                          "remaining": "synthetic_assessment_backlog"}}
    calls = {"reconcile": [], "health": [], "brief_reads": [],
             "queued": [], "deliveries": [], "waits": [], "threads": []}

    class StopFixtureLoop(BaseException):
        pass

    class FixtureEvent:
        def wait(self, seconds):
            calls["waits"].append(seconds)
            assert seconds == 60
            if len(calls["waits"]) >= len(outcomes):
                # Production wait is outside the broad per-tick Exception handler.
                raise StopFixtureLoop

    class FixtureThread:
        def __init__(self, *, target, name, daemon):
            assert name == "charlie-email-admin" and daemon is True
            self.target = target
            calls["threads"].append((name, daemon))

        def start(self):
            try:
                self.target()
            except StopFixtureLoop:
                return
            raise AssertionError("fixture loop did not reach its bounded wait")

    class FixtureClock:
        @classmethod
        def now(cls, tz):
            return FixtureDateTime(2026, 1, 5, hour, 0, 0, tzinfo=tz)

    class FixtureConfig:
        redirect_uri = "https://synthetic.invalid/oauth/callback"

    def reconcile(**_):
        index = len(calls["reconcile"])
        calls["reconcile"].append(index)
        assert index < len(outcomes)
        return dict(outcomes[index])

    def read_brief(binding, **_):
        calls["brief_reads"].append(binding)
        return brief

    def queue_brief(binding, day, text, *, email_items=None, **_):
        calls["queued"].append({"binding": binding, "day": day,
                                "text": text, "email_items": email_items})

    def observe_health(binding, link, **_):
        calls["health"].append((binding, link))

    def deliver(**_):
        calls["deliveries"].append(True)
        return {"success": True, "status": "synthetic_boundary_only"}

    for key, value in {"CHARLIE_EMAIL_ENABLED": "1", "RENDER": "true",
                       "RENDER_SERVICE_ID": "synthetic-service",
                       "RENDER_INSTANCE_ID": "synthetic-instance"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(email_runtime, "_started", False)
    monkeypatch.setattr(email_runtime, "oauth_config", lambda *_, **__: FixtureConfig())
    monkeypatch.setattr(email_runtime, "configured_binding", lambda *_, **__: "synthetic-owner")
    monkeypatch.setattr(email_runtime, "Thread", FixtureThread)
    monkeypatch.setattr(email_runtime, "Event", FixtureEvent)
    monkeypatch.setattr(email_runtime, "datetime", FixtureClock)
    monkeypatch.setattr(email_runtime, "reconcile_email", reconcile)
    monkeypatch.setattr(email_runtime.store, "email_brief", read_brief)
    monkeypatch.setattr(email_runtime.store, "queue_morning_brief", queue_brief)
    monkeypatch.setattr(email_runtime.store, "queue_reconnect_notice", observe_health)
    monkeypatch.setattr(email_runtime, "deliver_email_notifications", deliver)

    assert email_runtime.start_email_runtime() is True
    # Preserve the real process-local start guard as well as the cadence.
    assert email_runtime.start_email_runtime() is False
    assert len(calls["threads"]) == 1
    assert len(calls["waits"]) == len(outcomes)
    assert len(calls["reconcile"]) == len(outcomes)
    return calls, brief


def test_scheduled_entry_does_not_promote_retained_brief_without_committed_cycle(monkeypatch):
    for outcome in (
        {"success": False, "status": "email_cycle_held", "error_code": "synthetic_failure"},
        {"success": False, "status": "email_cycle_custody_uncertain"},
        {"success": True, "status": "email_cycle_not_due_or_claimed"},
        {"success": True, "status": "email_loop_disabled"},
        {"success": True, "status": "synthetic_unknown_cycle_status"},
        {},
    ):
        calls, _ = _run_synthetic_scheduled_ticks(monkeypatch, [outcome])
        assert calls["queued"] == []
        assert calls["brief_reads"] == []
        assert calls["health"] == [(
            "synthetic-owner", "https://synthetic.invalid/api/charlie/private/gmail/connect")]
        assert len(calls["deliveries"]) == 1


def test_scheduled_entry_queues_only_after_retained_cycle_and_preserves_descriptors(monkeypatch):
    calls, brief = _run_synthetic_scheduled_ticks(monkeypatch, [
        {"success": True, "status": "email_cycle_retained", "mailbox_write_count": 0}
    ])
    assert calls["brief_reads"] == ["synthetic-owner"]
    assert len(calls["queued"]) == 1
    queued = calls["queued"][0]
    assert queued["binding"] == "synthetic-owner"
    assert queued["day"].isoformat() == "2026-01-05"
    assert queued["text"] == brief["summary"]
    assert queued["email_items"] == brief["email_items"]
    assert len(queued["email_items"]) == 5
    assert len(calls["health"]) == len(calls["deliveries"]) == 1


def test_scheduled_entry_keeps_morning_hour_gate_after_retained_cycle(monkeypatch):
    calls, _ = _run_synthetic_scheduled_ticks(monkeypatch, [
        {"success": True, "status": "email_cycle_retained"}
    ], hour=7)
    assert calls["brief_reads"] == calls["queued"] == []
    assert len(calls["health"]) == len(calls["deliveries"]) == 1


def test_scheduled_entry_failed_then_noop_ticks_do_not_mask_a_later_retained_cycle(monkeypatch):
    calls, _ = _run_synthetic_scheduled_ticks(monkeypatch, [
        {"success": False, "status": "email_cycle_held", "error_code": "synthetic_failure"},
        {"success": True, "status": "email_cycle_not_due_or_claimed"},
        {"success": True, "status": "email_cycle_retained"},
    ])
    assert len(calls["health"]) == len(calls["deliveries"]) == 3
    assert calls["brief_reads"] == ["synthetic-owner"]
    assert len(calls["queued"]) == 1


def test_reconstructed_process_local_entry_still_requires_a_retained_cycle(monkeypatch):
    first, _ = _run_synthetic_scheduled_ticks(monkeypatch, [
        {"success": True, "status": "email_cycle_not_due_or_claimed"},
        {"success": False, "status": "email_cycle_custody_uncertain"},
    ])
    restarted, _ = _run_synthetic_scheduled_ticks(monkeypatch, [
        {"success": True, "status": "email_cycle_not_due_or_claimed"},
        {"success": True, "status": "email_cycle_retained"},
    ])
    assert first["queued"] == []
    assert len(restarted["queued"]) == 1
    assert len(first["health"]) == len(restarted["health"]) == 2
    # Queue-call counts are not an assertion about a persistent delivery ledger.
