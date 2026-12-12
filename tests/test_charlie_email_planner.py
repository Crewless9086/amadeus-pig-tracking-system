import json

import pytest

from modules.charlie.private_planner import plan_owner_intent
from modules.charlie.private_policy import authority_for_intent


ENV = {"CHARLIE_LLM_ENABLED": "1", "CHARLIE_LLM_MODEL": "gpt-4.1-mini-2025-04-14", "OPENAI_API_KEY": "synthetic"}


@pytest.mark.parametrize("text", ["Give me my Gmail Admin brief", "What needs my attention in email?",
    "Watter e-pos wag op my?", "Is there anything urgent in my inbox?", "Read charlnieuwendyk@gmail.com"])
def test_configured_front_door_receives_email_contract_and_selects_read_only(monkeypatch, text):
    from modules.charlie import private_planner
    observed = []
    class Reply:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): return json.dumps({"choices": [{"message": {"content": json.dumps({
            "type": "read_email_admin", "confidence": .99, "args": {}, "risk_flags": []})}}]}).encode()
    def budgeted(request, **kwargs):
        observed.append(json.loads(request.data))
        return Reply()
    monkeypatch.setattr(private_planner, "budgeted_urlopen", budgeted)
    result = plan_owner_intent(text, environ=ENV)
    assert result["type"] == "read_email_admin" and observed
    prompt = json.loads(observed[0]["messages"][1]["content"])
    assert prompt["email_output_contract"]["intent"] == "read_email_admin"
    assert "charlnieuwendyk@gmail.com" in prompt["email_output_contract"]["scope"]
    assert authority_for_intent(result["type"])["allowed"] is True
    assert result["explicit_owner_command"] is False


@pytest.mark.parametrize("confidence", [None, "0.99", True, float("nan"), .8])
def test_uncertainty_is_not_relabelled_as_confident_read(monkeypatch, confidence):
    from modules.charlie import private_planner
    class Reply:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): return json.dumps({"choices": [{"message": {"content": json.dumps({
            "type": "read_email_admin", "confidence": confidence})}}]}).encode()
    monkeypatch.setattr(private_planner, "budgeted_urlopen", lambda *_a, **_k: Reply())
    assert plan_owner_intent("Read my Gmail", environ=ENV)["type"] == "clarify"


def test_disabled_failed_and_foreign_account_do_not_fall_back_to_unrelated_domain(monkeypatch):
    from modules.charlie import private_planner
    assert plan_owner_intent("Gmail status", environ={})["type"] == "clarify"
    def fail(*_a, **_k): raise ValueError("synthetic")
    monkeypatch.setattr(private_planner, "budgeted_urlopen", fail)
    assert plan_owner_intent("Read email", environ=ENV)["type"] == "clarify"
    assert private_planner._email_read_intent("Read amadeusfarm572@gmail.com", {
        "type": "read_email_admin", "confidence": .99})["type"] == "clarify"
