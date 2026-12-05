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
