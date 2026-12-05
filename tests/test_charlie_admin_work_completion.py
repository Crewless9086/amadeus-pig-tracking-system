import unittest
import json
import urllib.error
from unittest.mock import patch

from modules.agents.charlie_release_auditor import REQUIRED_FILES, review_release_pr
from modules.agents.charlie_release_auditor import CHARLIE_RELEASE_AUDITOR
from modules.charlie.admin_work import record_worker_result
from modules.charlie.private_planner import plan_owner_intent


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
        self.assertEqual(plan_owner_intent(f"Is {item} completed?", environ={})["type"], "read_admin_work_item")
        self.assertEqual(plan_owner_intent(f"Resume {item}", environ={})["type"], "resume_admin_work_item")
        self.assertEqual(plan_owner_intent(f"Complete {item}", environ={})["type"], "complete_admin_work_item")
        for text in ("Deploy the CHARLIE Render release", "Review PR #1498 then merge it"):
            self.assertNotEqual(plan_owner_intent(text, environ={})["type"], "create_admin_work_item")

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
                plan = plan_owner_intent(text, environ={})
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
                plan = plan_owner_intent(text, environ={})
                self.assertEqual(plan['type'], expected)
                self.assertEqual(plan['args']['work_item_id'], item)
                self.assertTrue(plan['explicit_owner_command'])
        context = {'open_context': {'active_subject': {'type': 'admin_work', 'work_item_id': item}}}
        for text in ('retry it', 'hervat dit', 'continue this task review PR #1498'):
            plan = plan_owner_intent(text, context, environ={})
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
