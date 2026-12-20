"""Hosted coordination boundaries; synthetic store, no live effects."""
import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from modules.charlie import executive_runtime as runtime
from modules.charlie import executive_store as store


HOST = {"binding_id": "OWNER-SYNTHETIC", "identity": {
    "service_id": "srv-synthetic", "source_revision": "a" * 40,
    "instance_id": "srv-synthetic-instance",
    "process_nonce": "11111111-1111-4111-8111-111111111111"}}


class TickStore:
    def __init__(self):
        now = datetime.now(timezone.utc)
        self.lease = {**HOST["identity"], "binding_id": HOST["binding_id"],
                      "lease_id": "22222222-2222-4222-8222-222222222222",
                      "generation": 1, "policy_scope_sha256": "b" * 64}
        self.claim = {"success": True, "status": "ceo_tick_claimed",
                      "lease": self.lease, "policy_contract": {"scope": {}},
                      "claimed_at": now.isoformat(),
                      "cycle_deadline_at": (now + timedelta(seconds=90)).isoformat(),
                      "sweep_due": True}
        self.calls = []
        self.allow = True

    def claim_ceo_tick(self, binding, identity, **db):
        self.calls.append(("claim", binding, identity))
        return copy.deepcopy(self.claim), 200

    def heartbeat_ceo_tick(self, lease, **db):
        self.calls.append(("guard", copy.deepcopy(lease)))
        return {"success": self.allow, "policy_contract": {"scope": {}}}, 200 if self.allow else 409

    def finish_ceo_tick(self, lease, outcome, **db):
        self.calls.append(("finish", copy.deepcopy(lease), copy.deepcopy(outcome)))
        return {"success": True, "status": "ceo_tick_finished", "tick_status": outcome["status"]}, 200


class HostedCeoRuntimeTests(unittest.TestCase):
    def test_default_disabled_before_policy_or_store_access(self):
        with patch("modules.charlie.private_policy.private_policy", side_effect=AssertionError("no policy read")):
            self.assertIsNone(runtime._ceo_host_identity({}))
            self.assertFalse(runtime.start_ceo_runtime({}))

    def test_malformed_render_identity_refuses_before_policy(self):
        with patch("modules.charlie.private_policy.private_policy", side_effect=AssertionError("no policy read")):
            self.assertIsNone(runtime._ceo_host_identity({"CHARLIE_CEO_WORKER_ENABLED": "1", "RENDER": "true"}))

    def test_hosted_identity_requires_current_configured_owner(self):
        env = {"CHARLIE_CEO_WORKER_ENABLED": "1", "RENDER": "true",
               "RENDER_SERVICE_ID": "srv-synthetic", "RENDER_GIT_COMMIT": "a" * 40,
               "RENDER_INSTANCE_ID": "srv-synthetic-instance"}
        with patch("modules.charlie.private_policy.private_policy", return_value={"enabled": False}):
            self.assertIsNone(runtime._ceo_host_identity(env))
        with patch("modules.charlie.private_policy.private_policy", return_value={
                "enabled": True, "owner_user_id": "101", "owner_chat_id": "202"}):
            result = runtime._ceo_host_identity(env, process_nonce=HOST["identity"]["process_nonce"])
        self.assertEqual(result["identity"], HOST["identity"])
        self.assertTrue(result["binding_id"].startswith("OWNER-"))

    def test_unknown_claim_never_dispatches_or_retries(self):
        fake = TickStore()
        fake.claim = {"success": False, "status": "ceo_claim_uncertain", "lease": fake.lease,
                      "reconciliation_required": True, "retry_permitted": False}
        with patch.object(fake, "finish_ceo_tick", side_effect=AssertionError("no finish")):
            result, _ = runtime.run_hosted_ceo_tick(HOST, tick_store=fake,
                                                  work=lambda *_a, **_k: self.fail("no work"))
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual([x[0] for x in fake.calls], ["claim"])

    def test_work_requires_fresh_guard_and_finishes_exact_counts(self):
        fake = TickStore()

        def work(lease, policy, *, guard, sweep_due, db):
            self.assertEqual(lease, fake.lease)
            self.assertTrue(sweep_due)
            self.assertEqual(fake.calls[-1][0], "guard")
            self.assertTrue(guard())
            return {"success": True, "counts": {"processed_count": 2}, "sweep_completed": True}

        result, code = runtime.run_hosted_ceo_tick(HOST, tick_store=fake, work=work)
        self.assertEqual((code, result["tick_status"]), (200, "succeeded"))
        outcome = fake.calls[-1][2]
        self.assertEqual(outcome["counts"]["processed_count"], 2)
        self.assertTrue(outcome["sweep_completed"])
        self.assertEqual(len([x for x in fake.calls if x[0] == "finish"]), 1)

    def test_revoked_guard_blocks_work(self):
        fake = TickStore()
        fake.allow = False
        result, code = runtime.run_hosted_ceo_tick(HOST, tick_store=fake,
                                   work=lambda *_a, **_k: self.fail("no work after lost fence"))
        self.assertEqual(code, 503)
        self.assertTrue(result["reconciliation_required"])
        self.assertFalse(any(call[0] == "finish" for call in fake.calls))

    def test_work_cannot_claim_success_after_fence_loss(self):
        fake = TickStore()

        def work(*_a, guard, **_k):
            fake.allow = False
            self.assertFalse(guard())
            return {"success": True, "sweep_completed": True}

        result, code = runtime.run_hosted_ceo_tick(HOST, tick_store=fake, work=work)
        self.assertEqual(code, 503)
        self.assertTrue(result["reconciliation_required"])
        self.assertFalse(any(call[0] == "finish" for call in fake.calls))

    def test_invalid_claim_clock_requires_reconciliation_no_work(self):
        fake = TickStore()
        fake.claim["claimed_at"] = "not-a-clock"
        result, code = runtime.run_hosted_ceo_tick(HOST, tick_store=fake,
                                                  work=lambda *_a, **_k: self.fail("no work"))
        self.assertEqual(code, 503)
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual(len(fake.calls), 1)

    def test_claim_collection_delay_is_part_of_local_deadline(self):
        fake = TickStore()
        with patch.object(runtime, "monotonic", side_effect=[0, 91]):
            runtime.run_hosted_ceo_tick(HOST, tick_store=fake,
                work=lambda *_a, **_k: self.fail("expired during claim collection"))
        self.assertEqual([x[0] for x in fake.calls], ["claim", "finish"])
        self.assertEqual(fake.calls[-1][2]["status"], "failed")

    def test_guard_rechecks_expiry_after_waiting_for_its_lock(self):
        fake = TickStore()
        guard = runtime._CeoTickGuard(fake, fake.lease, 90)
        with patch.object(runtime, "monotonic", side_effect=[0, 91]):
            self.assertFalse(guard())
        self.assertEqual(fake.calls, [])

    def test_passive_recovery_requires_current_identity_and_db_expired_or_unowned(self):
        now = datetime.now(timezone.utc)
        observed = {"success": True, "status": "ceo_worker_status", "current_policy_status": "current",
                    "db_observed_at": now.isoformat(), "worker": {
                        "binding_id": HOST["binding_id"], "expected_service_id": "srv-synthetic",
                        "expected_source_revision": "a" * 40, "lease_id": "old",
                        "lease_until": (now + timedelta(seconds=1)).isoformat()}}
        self.assertFalse(runtime._ceo_passive_reconciled(HOST, observed))
        observed["worker"]["lease_until"] = (now - timedelta(seconds=1)).isoformat()
        self.assertTrue(runtime._ceo_passive_reconciled(HOST, observed))
        observed["worker"].update(lease_id=None, lease_until=None)
        self.assertTrue(runtime._ceo_passive_reconciled(HOST, observed))
        observed["current_policy_status"] = "policy_revoked"
        self.assertFalse(runtime._ceo_passive_reconciled(HOST, observed))

    def test_invalid_component_counts_fail_without_private_exception_text(self):
        fake = TickStore()
        result, code = runtime.run_hosted_ceo_tick(HOST, tick_store=fake,
            work=lambda *_a, **_k: {"success": True, "counts": {"processed_count": True}})
        self.assertEqual(code, 503)
        self.assertTrue(result["reconciliation_required"])
        self.assertFalse(any(call[0] == "finish" for call in fake.calls))

    def test_status_uses_current_ledger_and_omits_unapproved_fields(self):
        with patch("modules.charlie.private_policy.private_policy", return_value={"enabled": False,
                "llm_model": "existing-model", "llm_enabled": False, "token": "never-output"}), \
             patch("modules.oom_sakkie.model_budget.budget_status", return_value={"available": True,
                "spent_micro_usd": 7, "reserved_micro_usd": 3, "credentials": "never-output"}), \
             patch.object(store, "read_ceo_worker_status", side_effect=AssertionError("no unbound DB")):
            observed = store._ceo_scorecard_observation()
        self.assertEqual(observed["model_budget"]["spent_micro_usd"], 7)
        self.assertNotIn("never-output", str(observed))
        self.assertFalse(observed["configured_owner"])

    def test_native_default_orders_delivery_admin_work_and_aggregates_counts(self):
        fake, order = TickStore(), []
        fake.claim["policy_contract"]["scope"]["allowed_capabilities"] = [
            "private_ceo_notify", "github_pr_scope_read"]

        def delivery(*_a, **_k):
            order.append("delivery")
            return {"worker_counts": {"processed_count": 1}, "reconciliation_required": False}

        def admin(*_a, **_k):
            order.append("admin")
            return {"processed_count": 2}

        def work(*_a, **_k):
            order.append("work")
            return {"success": True, "counts": {"processed_count": 3}, "sweep_completed": True}

        with patch.object(runtime, "_deliver_hosted_ceo_notifications", delivery), \
             patch.object(runtime, "_run_hosted_ceo_admin", admin), \
             patch("modules.charlie.private_briefing.run_ceo_work", work):
            runtime.run_hosted_ceo_tick(HOST, tick_store=fake)
        self.assertEqual(order, ["delivery", "admin", "work"])
        self.assertEqual(fake.calls[-1][2]["counts"]["processed_count"], 6)

    def test_unknown_native_component_prevents_finish_and_other_effects(self):
        for component in ("delivery", "admin", "work"):
            fake = TickStore()
            fake.claim["policy_contract"]["scope"]["allowed_capabilities"] = [
                "private_ceo_notify", "github_pr_scope_read"]
            seen = []

            def delivery(*_a, **_k):
                seen.append("delivery")
                return {"worker_counts": {}, "reconciliation_required": component == "delivery"}

            def admin(*_a, **_k):
                seen.append("admin")
                return {"reconciliation_required": component == "admin"}

            def work(*_a, **_k):
                seen.append("work")
                return {"success": False, "counts": {}, "reconciliation_required": True}

            with patch.object(runtime, "_deliver_hosted_ceo_notifications", delivery), \
                 patch.object(runtime, "_run_hosted_ceo_admin", admin), \
                 patch("modules.charlie.private_briefing.run_ceo_work", work):
                result, code = runtime.run_hosted_ceo_tick(HOST, tick_store=fake)
            self.assertEqual(code, 503)
            self.assertTrue(result["reconciliation_required"])
            self.assertFalse(any(call[0] == "finish" for call in fake.calls))
            self.assertEqual(seen, ["delivery", "admin", "work"][:
                             {"delivery": 1, "admin": 2, "work": 3}[component]])

    def test_real_unknown_delivery_path_stops_admin_work_and_finish(self):
        # Exercise the actual delivery function through the actual default tick.
        # Only the existing store/policy/provider dependencies are synthetic.
        import sys
        from tests.test_charlie_hosted_delivery import Fixture, LEASE
        from modules.charlie import private_briefing
        for response in (
                ({"success": False, "status": "private_telegram_send_failed"}, 502),
                ({"success": True, "status": "private_telegram_sent",
                  "telegram_message_id": True, "telegram_chat_id": "22", "telegram_date": 1}, 200)):
            with patch.dict(sys.modules, {}):
                fixture = Fixture()
                fixture.response = response
                fixture.install()
                fake = TickStore()
                fake.lease = copy.deepcopy(LEASE)
                fake.claim["lease"] = copy.deepcopy(LEASE)
                fake.claim["policy_contract"]["scope"]["allowed_capabilities"] = [
                    "private_ceo_notify", "github_pr_scope_read"]
                host = {"binding_id": LEASE["binding_id"], "identity": {
                    key: LEASE[key] for key in HOST["identity"]}}
                with patch.object(runtime, "_run_hosted_ceo_admin") as admin, \
                     patch.object(private_briefing, "run_ceo_work") as work:
                    result, code = runtime.run_hosted_ceo_tick(host, tick_store=fake)
                self.assertEqual(code, 503)
                self.assertTrue(result["reconciliation_required"])
                self.assertEqual(result["lease"], LEASE)
                self.assertEqual(fixture.sender_calls, 1)
                self.assertTrue(fixture.completions[0]["uncertain"])
                admin.assert_not_called()
                work.assert_not_called()
                self.assertFalse(any(call[0] == "finish" for call in fake.calls))


if __name__ == "__main__":
    unittest.main()
