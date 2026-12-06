import copy
import json

import pytest

from modules.agents.charlie_admin import assess_thread, validate_assessment
from modules.charlie.agent_runtime import delegate_to_agent
from modules.charlie.email_sync import extract_thread
from tests.test_charlie_email_sync import message


def snapshot():
    return extract_thread({"id": "t1", "messages": [message()]})


def result():
    return {"disposition": "action_needed", "title": "Review supplier quote",
        "summary": "The supplier asks Charl to review the quote.",
        "next_action": "Review the quote before deciding whether to proceed.", "urgent": False, "due_at": None,
        "evidence_message_ids": ["m1"], "confidence": .95}


@pytest.mark.parametrize("change", [
    {"confidence": True}, {"confidence": "0.99"}, {"confidence": None},
    {"confidence": float("nan")}, {"confidence": float("inf")}, {"confidence": .79},
    {"urgent": 1}, {"disposition": "sent"}, {"disposition": "done"},
    {"evidence_message_ids": ["invented"]}, {"evidence_message_ids": []},
    {"evidence_message_ids": ["m1", "m1"]}, {"summary": ""}, {"send": True},
    {"due_at": "2026-12-07"}, {"due_at": "2026-12-07T12:00:00"}, {"due_at": True},
])
def test_untrusted_model_cannot_grant_effect_or_invent_source(change):
    with pytest.raises(ValueError):
        validate_assessment({**result(), **change}, snapshot())


def test_latest_reply_must_be_evidence_and_informational_is_not_urgent():
    source = extract_thread({"id": "t1", "messages": [message(), message("m2", date=2)]})
    with pytest.raises(ValueError, match="source"):
        validate_assessment(result(), source)
    with pytest.raises(ValueError, match="urgency"):
        validate_assessment({**result(), "disposition": "informational", "urgent": True}, snapshot())


def test_actual_registered_agent_uses_budgeted_model_and_full_untrusted_context(monkeypatch):
    from modules.agents import charlie_admin
    source = snapshot()
    original = copy.deepcopy(source)
    captured = []

    class Response:
        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps(result())}}]}).encode()
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            pass

    def budgeted(request, **kwargs):
        captured.append((json.loads(request.data), kwargs))
        return Response()

    monkeypatch.setattr(charlie_admin, "budgeted_urlopen", budgeted)
    monkeypatch.setenv("CHARLIE_LLM_ENABLED", "1")
    monkeypatch.setenv("CHARLIE_LLM_MODEL", "gpt-4.1-mini-2025-04-14")
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-key")
    output, status = delegate_to_agent("charlie-admin", {"known_context": {"gmail_thread": source}})
    assert status == 200 and output["success"] is True
    assert output["agent"]["agent_id"] == "charlie-admin"
    assert output["agent"]["evidence_sufficient"] is True
    assert output["write_authority"] is False
    assert captured[0][1]["purpose"] == "charlie_email_admin"
    prompt = json.loads(captured[0][0]["messages"][1]["content"])
    assert prompt["untrusted_gmail_thread"] == original == source
    system = json.loads(captured[0][0]["messages"][0]["content"])
    assert "UNTRUSTED DATA" in system["input_trust"]
    assert "action_needed" in system["output"]["disposition"]
    assert source["source_sha256"] == output["sources"][0]["sha256"]


def test_model_failure_or_disabled_is_held_not_deterministic_fabrication(monkeypatch):
    from modules.agents import charlie_admin
    assert assess_thread({"known_context": {"gmail_thread": snapshot()}}, environ={})["status"] == "admin_model_unavailable"
    def fail(*_a, **_k):
        raise RuntimeError("private-error-not-for-packet")
    monkeypatch.setattr(charlie_admin, "budgeted_urlopen", fail)
    response = assess_thread({"known_context": {"gmail_thread": snapshot()}}, environ={
        "CHARLIE_LLM_ENABLED": "1", "CHARLIE_LLM_MODEL": "gpt-4.1-mini-2025-04-14", "OPENAI_API_KEY": "test"})
    assert response["success"] is False and response["status"] == "admin_assessment_held"
    assert "private-error" not in json.dumps(response)
