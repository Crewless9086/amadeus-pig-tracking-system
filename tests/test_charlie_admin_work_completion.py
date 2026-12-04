import unittest

from modules.charlie.admin_work import record_worker_result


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
    def _save(self, result):
        cursor = FakeCursor()
        saved, code = record_worker_result(
            "OWNER", "AWI-1234567890ABCDEF1234",
            agent_id="charlie-release-auditor", result=result, verified=True,
            connect_factory=lambda _url: FakeConnection(cursor), database_url="postgres://test",
        )
        return saved, code, cursor.params

    def test_release_audit_with_failed_gate_stays_open_for_owner(self):
        saved, code, params = self._save({
            "success": True,
            "release_gate_passed": False,
            "direct_answer": "The release gate is not met.",
            "agent": {"evidence_sufficient": True, "run_id": "RUN-1"},
        })

        self.assertEqual(code, 200)
        self.assertEqual(saved["work_item"]["status"], "waiting_owner")
        self.assertFalse(params["verified"])

    def test_release_audit_closes_only_when_gate_and_evidence_pass(self):
        saved, code, params = self._save({
            "success": True,
            "release_gate_passed": True,
            "direct_answer": "The release gate passed.",
            "agent": {"evidence_sufficient": True, "run_id": "RUN-2"},
        })

        self.assertEqual(code, 200)
        self.assertEqual(saved["work_item"]["status"], "done")
        self.assertTrue(params["verified"])


if __name__ == "__main__":
    unittest.main()

