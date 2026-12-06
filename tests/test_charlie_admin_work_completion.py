import unittest
import json
import urllib.error
from unittest.mock import patch

from modules.agents.charlie_release_auditor import REQUIRED_FILES, review_release_pr
from modules.agents.charlie_release_auditor import CHARLIE_RELEASE_AUDITOR
from modules.charlie.admin_work import record_worker_result
from modules.charlie.private_planner import plan_owner_intent, _deterministic_plan


def parse_admin_guard(text, context=None, **_kwargs):
    """Parser safety only; never a configured semantic front-door test."""
    return _deterministic_plan(text, context or {})


class FakeCursor:
    def __init__(self):
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, _query, params):
        self.params = params

    def fetchone(self):
        p = self.params
        return (
            "AWI-1234567890ABCDEF1234", "OWNER", "Review the release", "",
            p["status"], p["agent"], p["next"], None, None, None,
            {}, {}, p["run_id"],
        )


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return self._cursor


class CharlieAdminWorkCompletionTests(unittest.TestCase):
    def test_rate_limit_is_reported_without_an_immediate_repair_request(self):
        def limited(*args, **kwargs):
            raise urllib.error.HTTPError("https://api.github.com/", 403, "rate limited",
                {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800000000"}, None)
        result = review_release_pr({}, http_open=limited)
        self.assertFalse(result["success"])
        self.assertEqual(result["source_http_status"], 403)
        self.assertTrue(result["source_rate_limited"])
        self.assertTrue(result["source_retry_at"].endswith("+00:00"))
        with patch("modules.agents.charlie_release_auditor.review_release_pr") as retry:
            self.assertEqual(CHARLIE_RELEASE_AUDITOR.repair_handler({}, result, []), result)
            retry.assert_not_called()

    def test_status_question_cannot_close_work_and_release_words_cannot_dispatch(self):
        item = "AWI-1234567890ABCDEF1234"
        self.assertEqual(parse_admin_guard(f"Is {item} completed?", environ={})["type"], "read_admin_work_item")
        self.assertEqual(parse_admin_guard(f"Resume {item}", environ={})["type"], "resume_admin_work_item")
        self.assertEqual(parse_admin_guard(f"Complete {item}", environ={})["type"], "complete_admin_work_item")
        for text in ("Deploy the CHARLIE Render release", "Review PR #1498 then merge it"):
            self.assertNotEqual(parse_admin_guard(text, environ={})["type"], "create_admin_work_item")

    def test_admin_target_and_intent_family(self):
        item = "AWI-1234567890ABCDEF1234"
        other = "AWI-1234567890ABCDEF5678"
        negative = [f"Mark {item} as waiting for supplier", f"Mark {item} as not done",
                    f"Complete {item} if the supplier replies", f"Complete {item} and {other}",
                    f"Is {item} done?", f"Mark {item} complete?", f"Do not complete {item}",
                    f"Moenie {item} voltooi nie", f"Merk {item} as wagtend", f"Voltooi {item} indien gereed",
                    f"Voltooi {item} as die verskaffer antwoord", f"Review PR #1498 and complete {item}"]
        for text in negative:
            with self.subTest(text=text):
                plan = parse_admin_guard(text, environ={})
                self.assertNotIn(plan['type'], {'complete_admin_work_item', 'resume_admin_work_item', 'create_admin_work_item'})
        positives = {f"Mark {item} as completed": 'complete_admin_work_item',
                     f"Merk {item} as afgehandel": 'complete_admin_work_item',
                     f"Voltooi {item} asseblief": 'complete_admin_work_item',
                     f"Could you please complete {item}?": 'complete_admin_work_item',
                     f"Kan jy {item} voltooi?": 'complete_admin_work_item',
                     f"Retry {item} review PR #1498": 'resume_admin_work_item',
                     f"Hervat {item}": 'resume_admin_work_item',
                     f"Kan jy {item} weer probeer?": 'resume_admin_work_item'}
        for text, expected in positives.items():
            with self.subTest(text=text):
                plan = parse_admin_guard(text, environ={})
                self.assertEqual(plan['type'], expected)
                self.assertEqual(plan['args']['work_item_id'], item)
                self.assertTrue(plan['explicit_owner_command'])
        context = {'open_context': {'active_subject': {'type': 'admin_work', 'work_item_id': item}}}
        for text in ('retry it', 'hervat dit', 'continue this task review PR #1498'):
            plan = parse_admin_guard(text, context, environ={})
            self.assertEqual(plan['type'], 'resume_admin_work_item')
            self.assertEqual(plan['args']['work_item_id'], item)

    def test_admin_semantics_cannot_invent_target_effect_or_authority(self):
        from modules.charlie.private_planner import _validated_admin_semantics
        item = "AWI-1234567890ABCDEF1234"
        subject = {'work_item_id': item, 'reference': 'explicit'}
        proposal = {'type': 'complete_admin_work_item', 'confidence': .99, 'args': {'work_item_id': item},
                    'administrative_meaning': {'speech_act': 'request', 'polarity': 'affirmative', 'conditional': False, 'desired_state': 'done'}}
        for text in (f"Mark {item} as waiting", f"Do not close {item}", f"Is {item} done", f"I think {item} is done", f"Complete {item} if ready", f"Moenie {item} voltooi nie"):
            with self.subTest(text=text):
                self.assertNotEqual(_validated_admin_semantics(text, subject, proposal)['type'], 'complete_admin_work_item')
        self.assertEqual(_validated_admin_semantics(f"Please finish up {item}", subject, proposal)['type'], 'complete_admin_work_item')
        changed = {**proposal, 'args': {'work_item_id': 'AWI-1234567890ABCDEF5678'}}
        self.assertEqual(_validated_admin_semantics(f"Complete {item}", subject, changed)['type'], 'clarify')
        for meaning in ({'speech_act': 'question', 'polarity': 'affirmative', 'conditional': False, 'desired_state': 'done'},
                        {'speech_act': 'request', 'polarity': 'negative', 'conditional': False, 'desired_state': 'done'},
                        {'speech_act': 'request', 'polarity': 'affirmative', 'conditional': 0, 'desired_state': 'done'}):
            self.assertNotEqual(_validated_admin_semantics(f"Complete {item}", subject, {**proposal, 'administrative_meaning': meaning})['type'], 'complete_admin_work_item')

    def test_configured_semantic_front_door_retains_target_and_denies_rewritten_meaning(self):
        item = "AWI-1234567890ABCDEF1234"
        proposal = {'type': 'resume_admin_work_item', 'confidence': .99,
                    'args': {'work_item_id': item}, 'administrative_meaning':
                    {'speech_act': 'request', 'polarity': 'affirmative', 'conditional': False, 'desired_state': 'resume'}}
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps({'choices':[{'message':{'content':json.dumps(proposal)}}]}).encode()
        env = {'CHARLIE_LLM_ENABLED':'1','CHARLIE_LLM_MODEL':'fixture','OPENAI_API_KEY':'fixture'}
        with patch('modules.charlie.private_planner.budgeted_urlopen', return_value=Response()) as call:
            plan = plan_owner_intent(f'Retry {item} review PR #1498', environ=env)
            self.assertEqual(plan['type'], 'resume_admin_work_item')
            self.assertEqual(plan['args']['work_item_id'], item)
            self.assertEqual(call.call_count, 1)
        proposal.update(type='complete_admin_work_item')
        proposal['administrative_meaning']['desired_state']='done'
        with patch('modules.charlie.private_planner.budgeted_urlopen', return_value=Response()):
            for text in (f'Mark {item} as waiting', f'Complete {item} once ready', f'Voltooi {item} sodra gereed', f'Complete {item} tomorrow', f'Can you tell me whether {item} is done', f'Retry {item} review completed work', f'Complete {item} or retry it'):
                with self.subTest(text=text):
                    self.assertNotEqual(plan_owner_intent(text, environ=env)['type'], 'complete_admin_work_item')

    def test_auditor_refuses_moving_revision_partial_file_list_and_foreign_repo(self):
        class Response:
            status = 200
            def __init__(self, body): self.body = json.dumps(body).encode()
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, limit): return self.body
        metadata = {"number": 1498, "head": {"sha": "a" * 40},
                    "base": {"sha": "b" * 40, "repo": {"full_name": "Crewless9086/amadeus-pig-tracking-system"}},
                    "changed_files": len(REQUIRED_FILES)}
        files = [{"filename": name} for name in REQUIRED_FILES]
        variants = (
            (metadata, files, {**metadata, "head": {"sha": "c" * 40}}),
            (metadata, files[:-1], metadata),
            ({**metadata, "base": {"repo": {"full_name": "another/repo"}}}, files, metadata),
            (metadata, files + files[:1], metadata),
        )
        for responses in variants:
            stream = iter(responses)
            result = review_release_pr({}, http_open=lambda *a, **k: Response(next(stream)))
            self.assertFalse(result["success"])
            self.assertNotIn("release_gate_passed", result)

    def _save(self, result):
        cursor = FakeCursor()
        saved, code = record_worker_result(
            "OWNER", "AWI-1234567890ABCDEF1234",
            agent_id="charlie-release-auditor", result=result, verified=True,
            expected_run_id="CLAIM-1",
            connect_factory=lambda _url: FakeConnection(cursor), database_url="postgres://test",
        )
        return saved, code, cursor.params


    def test_release_auditor_requires_all_expected_files_and_rejects_extras(self):
        class Response:
            status = 200

            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return self.body

        def audit(paths):
            metadata = {"number": 1498, "head": {"sha": "a" * 40},
                        "base": {"sha": "b" * 40, "repo": {"full_name": "Crewless9086/amadeus-pig-tracking-system"}},
                        "changed_files": len(paths), "state": "open", "merged": False}
            def opener(request, timeout):
                body = [{"filename": path} for path in paths] if "/files?" in request.full_url else metadata
                return Response(json.dumps(body).encode())
            return review_release_pr({}, http_open=opener)

        passed = audit(REQUIRED_FILES)
        self.assertTrue(passed["release_gate_passed"])

        incomplete = audit(REQUIRED_FILES - {"modules/charlie/private_policy.py"})
        self.assertFalse(incomplete["release_gate_passed"])
        self.assertIn("modules/charlie/private_policy.py",
                      next(row["value"] for row in incomplete["facts"] if row["name"] == "required_files_missing"))

        out_of_scope = audit(REQUIRED_FILES | {"docs/other-project.md"})
        self.assertFalse(out_of_scope["release_gate_passed"])
        self.assertEqual(
            next(row["value"] for row in out_of_scope["facts"] if row["name"] == "unexpected_files"),
            ["docs/other-project.md"],
        )

    def test_release_audit_with_failed_gate_keeps_external_followup(self):
        saved, code, params = self._save({
            "success": True,
            "release_gate_passed": False,
            "direct_answer": "The release gate is not met.",
            "agent": {"agent_id": "charlie-release-auditor", "evidence_sufficient": True, "run_id": "RUN-1"},
        })

        self.assertEqual(code, 200)
        self.assertEqual(saved["work_item"]["status"], "waiting_external")
        self.assertFalse(params["verified"])

    def test_release_audit_closes_only_when_gate_and_evidence_pass(self):
        saved, code, params = self._save({
            "success": True,
            "release_gate_passed": True,
            "direct_answer": "The release gate passed.",
            "agent": {"agent_id": "charlie-release-auditor", "evidence_sufficient": True, "run_id": "RUN-2"},
        })

        self.assertEqual(code, 200)
        self.assertEqual(saved["work_item"]["status"], "done")
        self.assertTrue(params["verified"])


if __name__ == "__main__":
    unittest.main()


class CharlieAdminIngressTests(unittest.TestCase):
    """Exercise the registered webhook, retaining actual private authentication."""
    def setUp(self):
        import os
        from flask import Flask
        from modules.charlie import routes, private_runtime
        from tests.test_charlie_private_runtime import ENV, HEADERS, FakeStore
        self.routes, self.runtime = routes, private_runtime
        self.env = patch.dict(os.environ, ENV, clear=True)
        self.env.start(); self.addCleanup(self.env.stop)
        self.headers = HEADERS
        app = Flask(__name__); app.register_blueprint(routes.charlie_bp, url_prefix="/api")
        self.client = app.test_client(); self.store = FakeStore()
        self.url = "/api/charlie/build-relay/telegram/webhook"
        self.payload = {"update_id": "route-aw-1", "callback_query": {"id": "callback-aw-1",
            "from": {"id": 10}, "message": {"chat": {"id": 10, "type": "private"}},
            "data": "aw:AWI-1234567890ABCDEF1234:ABCDEF123456"}}

    def test_aw_owner_secret_and_duplicate_update_through_registered_route(self):
        with patch.object(self.runtime, "_StoreFacade", return_value=self.store), \
             patch.object(self.runtime, "execute_private_tool", return_value=({"summary": "Retained review"}, 200)) as tool, \
             patch.object(self.runtime, "answer_private_callback") as answer, \
             patch.object(self.runtime, "send_private_telegram_message", return_value=({"status": "sent"}, 200)) as sender, \
             patch.object(self.routes, "handle_charlie_telegram_webhook") as core:
            first = self.client.post(self.url, json=self.payload, headers=self.headers)
            second = self.client.post(self.url, json=self.payload, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.json["status"], "duplicate_update_ignored")
        self.assertEqual(tool.call_args.args[:2], ("resume_admin_work_item", {
            "work_item_id": "AWI-1234567890ABCDEF1234", "expected_version": "ABCDEF123456"}))
        tool.assert_called_once(); answer.assert_called_once(); sender.assert_called_once(); core.assert_not_called()
        self.assertEqual(len(self.store.completions), 1)

    def test_aw_denied_secret_owner_chat_and_malformed_card_do_not_execute(self):
        from copy import deepcopy
        for kind in ("secret", "owner", "chat", "group", "malformed"):
            with self.subTest(kind=kind):
                body = deepcopy(self.payload); headers = dict(self.headers)
                if kind == "secret": headers["X-Telegram-Bot-Api-Secret-Token"] = "wrong"
                if kind == "owner": body["callback_query"]["from"]["id"] = 11
                if kind == "chat": body["callback_query"]["message"]["chat"]["id"] = 11
                if kind == "group": body["callback_query"]["message"]["chat"]["type"] = "group"
                if kind == "malformed": body["callback_query"]["data"] = "aw:invalid"
                with patch.object(self.runtime, "_StoreFacade", return_value=self.store), \
                     patch.object(self.runtime, "execute_private_tool") as tool, \
                     patch.object(self.runtime, "answer_private_callback") as answer, \
                     patch.object(self.routes, "handle_charlie_telegram_webhook") as core:
                    response = self.client.post(self.url, json=body, headers=headers)
                self.assertEqual(response.status_code, 403 if kind == "secret" else 400 if kind == "malformed" else 200)
                tool.assert_not_called(); answer.assert_not_called(); core.assert_not_called()
        self.assertEqual(len(self.store.intents), 0)

    def test_callback_family_routing_and_existing_cm_fallback_unchanged(self):
        from copy import deepcopy
        for data, private, denied in (("cp:bundle:approve", True, False), ("cm:mission:approve", True, False),
                ("cm:mission:approve", True, True), ("other:opaque", False, False)):
            with self.subTest(data=data, denied=denied):
                body = deepcopy(self.payload); body["callback_query"]["data"] = data
                with patch.object(self.routes, "handle_private_telegram_webhook", return_value=({"status": "private"}, 403 if denied else 200)) as handler, \
                     patch.object(self.routes, "handle_charlie_telegram_webhook", return_value=({"status": "core"}, 200)) as core:
                    self.client.post(self.url, json=body, headers=self.headers)
                self.assertEqual(handler.call_count, int(private))
                self.assertEqual(core.call_count, int(not private or denied))


class CharlieAdminSemanticEntryTests(unittest.TestCase):
    ENV = {"CHARLIE_LLM_ENABLED": "1", "CHARLIE_LLM_MODEL": "gpt-4.1-mini", "OPENAI_API_KEY": "synthetic"}

    def proposal(self, kind, args=None, state="create"):
        return {"type": kind, "confidence": .99, "args": args or {}, "risk_flags": [],
            "administrative_meaning": {"speech_act": "request", "polarity": "affirmative", "conditional": False, "desired_state": state}}

    def classify(self, text, proposal, context=None):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps({"choices": [{"message": {"content": json.dumps(proposal)}}]}).encode()
        with patch("modules.charlie.private_planner.budgeted_urlopen", return_value=Response()) as call:
            result = plan_owner_intent(text, context, environ=self.ENV)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.kwargs["purpose"], "charlie_private_plan")
        return result

    def test_initial_english_afrikaans_and_list_enter_semantic_front(self):
        proposal = self.proposal("create_admin_work_item", {"worker_type": "release_pr_scope_review", "title": "invented"})
        for text in ("Please review PR #1498 against CHARLIE Render Release 1. Keep this read-only.",
                     "Could you inspect PR #1498 please?", "Kan jy asseblief PR #1498 hersien?"):
            with self.subTest(text=text):
                result = self.classify(text, proposal)
                self.assertEqual(result["type"], "create_admin_work_item")
                self.assertTrue(result["explicit_owner_command"])
                self.assertEqual(result["args"]["details"], text)
                self.assertNotEqual(result["args"]["title"], "invented")
        self.assertEqual(self.classify("my tasks", self.proposal("read_admin_work_items", state="read"))["type"], "read_admin_work_items")

    def test_retained_status_and_retry_enter_semantic_front(self):
        item = "AWI-1234567890ABCDEF1234"
        for text, kind, state in ((f"What is happening with {item}?", "read_admin_work_item", "read"),
                                  (f"Retry {item}", "resume_admin_work_item", "resume")):
            result = self.classify(text, self.proposal(kind, {"work_item_id": item}, state))
            self.assertEqual(result["type"], kind)

    def test_unavailable_or_uncertain_semantics_never_falls_back_to_admin_write(self):
        for text in ("Please review PR #1498", "track this genuine commitment", "my tasks", "Complete AWI-1234567890ABCDEF1234"):
            with self.subTest(text=text):
                self.assertEqual(plan_owner_intent(text, environ={})["type"], "clarify")
                for error in (OSError("synthetic"), ValueError("synthetic")):
                    with patch("modules.charlie.private_planner.budgeted_urlopen", side_effect=error):
                        self.assertEqual(plan_owner_intent(text, environ=self.ENV)["type"], "clarify")
                self.assertEqual(self.classify(text, {"type": "clarify", "confidence": .4})["type"], "clarify")
        for proposal in (self.proposal("create_admin_work_item", {"worker_type": "release_pr_scope_review"}),):
            proposal["confidence"] = .4
            self.assertEqual(self.classify("Please review PR #1498", proposal)["type"], "clarify")

    def test_initial_adversarial_semantic_authority_and_target_substitution(self):
        proposal = self.proposal("create_admin_work_item", {"worker_type": "release_pr_scope_review"})
        for text in ("Do not review PR #1498", "Is PR #1498 done?", "Can you tell me whether PR #1498 is done", "Review PR #1498 or deploy it", "Review PR #1498 if ready", "Review PR #1499", "Review PR #1498 and PR #1499", "Moenie PR #1498 hersien nie", "Is PR #1498 klaar?", "Hersien PR #1498 indien gereed"):
            with self.subTest(text=text):
                self.assertNotEqual(self.classify(text, proposal)["type"], "create_admin_work_item")
        changed = {**proposal, "args": {"worker_type": "arbitrary_worker"}}
        self.assertEqual(self.classify("Review PR #1498", changed)["type"], "clarify")


class CharlieRetainedSemanticUncertaintyTests(unittest.TestCase):
    def test_foreign_pr_suffix_cannot_retarget_fixed_worker(self):
        from modules.charlie.private_planner import _validated_admin_semantics
        item = "AWI-1234567890ABCDEF1234"
        subject = {"work_item_id": item, "reference": "explicit"}
        proposal = {"type": "resume_admin_work_item", "confidence": .99, "args": {"work_item_id": item},
            "administrative_meaning": {"speech_act": "request", "polarity": "affirmative", "conditional": False, "desired_state": "resume"}}
        for text in (f"Retry {item} review PR #1499", f"Hervat {item} kontroleer PR #1499", f"Retry {item} review PR #1498 in another/repository", f"Retry {item} review https://github.com/another/repository/pull/1498", f"Retry {item} review another/repository#1498"):
            self.assertEqual(_validated_admin_semantics(text, subject, proposal)["type"], "clarify")

    def test_read_uncertainty_is_not_promoted_to_deterministic_confidence(self):
        from modules.charlie.private_planner import _validated_admin_semantics
        item = "AWI-1234567890ABCDEF1234"; subject = {"work_item_id": item, "reference": "explicit"}
        for confidence in (None, "0.99", float("nan"), .3, True):
            result = _validated_admin_semantics(f"Is {item} done?", subject,
                {"type": "read_admin_work_item", "confidence": confidence})
            self.assertEqual(result["type"], "clarify")
        result = _validated_admin_semantics(f"Is {item} done?", subject,
            {"type": "read_admin_work_item", "confidence": .91})
        self.assertEqual(result["confidence"], .91)


class CharlieClosedReviewTargetTests(unittest.TestCase):
    def test_complete_source_target_family(self):
        from modules.charlie.private_planner import _release_review_target_matches
        for text in ("PR #1498", "PR1498 in Crewless9086/amadeus-pig-tracking-system", "Crewless9086/amadeus-pig-tracking-system#1498", "https://github.com/Crewless9086/amadeus-pig-tracking-system/pull/1498", "https://api.github.com/repos/Crewless9086/amadeus-pig-tracking-system/pulls/1498", "Crewless9086/amadeus-pig-tracking-system/pull/1498", "#1498"):
            self.assertTrue(_release_review_target_matches(text, require_pr=True), text)
        for text in ("PR #1499", "PR #1498 in another/repository", "another/repository#1498", "https://github.com/another/repository/pull/1498", "https://github.com/Crewless9086/amadeus-pig-tracking-system/pull/1499", "https://gitlab.com/Crewless9086/amadeus-pig-tracking-system/pull/1498", "PR #", "PR #1499x", "PR1498extra", "PR #1498 and PR #", "crewless9086/amadeus-pig-tracking-system/pull/1499", "crewless9086/amadeus-pig-tracking-system#1498extra", "#1499", "#"):
            self.assertFalse(_release_review_target_matches(text, require_pr=True), text)


class CharlieCompleteReviewTokenTests(unittest.TestCase):
    def test_malformed_reference_cannot_authorize_initial_or_retained_review(self):
        fixture = CharlieAdminSemanticEntryTests()
        item = "AWI-1234567890ABCDEF1234"
        create = fixture.proposal("create_admin_work_item", {"worker_type": "release_pr_scope_review"})
        retry = fixture.proposal("resume_admin_work_item", {"work_item_id": item}, "resume")
        for suffix in ("PR #", "PR #1499x", "PR1498extra", "crewless9086/amadeus-pig-tracking-system/pull/1499", "PR #1498 and PR #"):
            with self.subTest(suffix=suffix):
                self.assertEqual(fixture.classify("Review " + suffix, create)["type"], "clarify")
                self.assertEqual(fixture.classify(f"Retry {item} review " + suffix, retry)["type"], "clarify")


class CharlieSupportedHashTargetTests(unittest.TestCase):
    def test_supported_hash_target_uses_same_semantic_boundary(self):
        fixture = CharlieAdminSemanticEntryTests()
        proposal = fixture.proposal("create_admin_work_item", {"worker_type": "release_pr_scope_review"})
        for text in ("Please review #1498", "Could you inspect #1498?"):
            with self.subTest(text=text):
                self.assertEqual(fixture.classify(text, proposal)["type"], "create_admin_work_item")
                self.assertEqual(plan_owner_intent(text, environ={})["type"], "clarify")
                with patch("modules.charlie.private_planner.budgeted_urlopen", side_effect=OSError("synthetic")) as call:
                    self.assertEqual(plan_owner_intent(text, environ=fixture.ENV)["type"], "clarify")
                    call.assert_called_once()


class CharlieModelOutputContractTests(unittest.TestCase):
    def test_actual_outgoing_request_supplies_every_existing_admin_argument(self):
        from modules.charlie.private_planner import ADMINISTRATIVE_OUTPUT_CONTRACT
        fixture = CharlieAdminSemanticEntryTests()
        proposal = fixture.proposal("create_admin_work_item", {"worker_type": "release_pr_scope_review"})
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps({"choices": [{"message": {"content": json.dumps(proposal)}}]}).encode()
        with patch("modules.charlie.private_planner.budgeted_urlopen", return_value=Response()) as call:
            result = plan_owner_intent("Please review PR #1498", environ=fixture.ENV)
        self.assertEqual(result["type"], "create_admin_work_item")
        request = json.loads(call.call_args.args[0].data)
        prompt = json.loads(request["messages"][-1]["content"])
        contract = prompt["administrative_output_contract"]
        self.assertEqual(contract, ADMINISTRATIVE_OUTPUT_CONTRACT)
        self.assertEqual(set(contract["intents"]), {"create_admin_work_item", "read_admin_work_items", "read_admin_work_item", "complete_admin_work_item", "resume_admin_work_item"})
        self.assertEqual(contract["closed_readonly_review"]["worker_type"], "release_pr_scope_review")
        self.assertEqual(contract["closed_readonly_review"]["repository"], "Crewless9086/amadeus-pig-tracking-system")
        self.assertEqual(contract["closed_readonly_review"]["pull_request_number"], 1498)
        self.assertEqual(set(contract["administrative_meaning"]["exact_fields"]), {"speech_act", "polarity", "conditional", "desired_state"})
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(call.call_args.kwargs["purpose"], "charlie_private_plan")
