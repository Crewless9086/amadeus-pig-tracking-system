"""Pure hosted work glue tests; real owning functions, synthetic store/source boundaries."""
import copy
import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from modules.charlie import private_briefing as work
from modules.charlie import private_executive as executive

BASE_NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
LEASE = {"binding_id": "OWNER", "service_id": "srv-test", "source_revision": "a" * 40,
         "instance_id": "srv-test-instance", "process_nonce": "11111111-1111-4111-8111-111111111111",
         "lease_id": "22222222-2222-4222-8222-222222222222", "generation": 1,
         "policy_scope_sha256": "b" * 64}
CAPS = ["charlie.ceo.worker", "read_email_admin", "read_admin_work_items", "read_admin_work_item", "private_ceo_notify"]
RESOURCES = ["gmail_mailbox:charlnieuwendyk@gmail.com", "charlie_owner:OWNER", "telegram_private:10"]

def item(identifier="FOLLOWUP-A", goal=None):
    value = {"follow_up_id": identifier, "request": "Read the retained item", "binding_id": "OWNER",
             "source_message_id": "SOURCE-A", "due_at": (BASE_NOW - timedelta(minutes=1)).isoformat(),
             "status": "pending", "read_spec": {"intent_type": "read_admin_work_item", "args": {"work_item_id": "AWI-A"},
                                                   "subject": {"type": "admin_work", "work_item_id": "AWI-A"}}}
    if goal is not None: value["goal_id"] = goal
    return value

class Database:
    def __init__(self, now=BASE_NOW, items=None):
        self.now = now
        self.deadline = now + timedelta(seconds=90)
        self.lease_until = now + timedelta(seconds=120)
        self.lease = copy.deepcopy(LEASE)
        self.contract = {"policy_id": "POLICY-A", "scope_sha256": "b" * 64,
            "activated_at": (now - timedelta(days=1)).isoformat(),
            "scope": {"version": "charlie_ceo_scope_v1", "binding_id": "OWNER",
                      "allowed_capabilities": CAPS[:], "allowed_resource_ids": RESOURCES[:], "allowed_goal_ids": ["GOAL-A"]}}
        self.context = {"scheduled_reads_v1": copy.deepcopy(items or []), "pending_follow_ups": [], "unrelated": "preserve"}
        self.goals = [("GOAL-A", "Approved goal", "active", 100, "Verify a retained read", "administration", ["Retained source was assessed"], ["Read only"])]
        self.commands, self.keys, self.outbox = {}, {}, {}
        self.open = self.locks = 0
        self.queries = []
        self.revoked = False
        self.reject_notify = False
        self.fail_commit_after_enqueue = False
        self.expire_on_enqueue = False
        self.enqueues = 0
        self.source_calls = []
        self.source_contexts = []
    def connect(self, *args, **kwargs): return Connection(self)
    def current(self): return not self.revoked and self.now < self.deadline and self.now < self.lease_until

class Connection:
    def __init__(self, db): self.db, self.locked = db, False
    def __enter__(self):
        self.db.open += 1
        self.before = copy.deepcopy((self.db.context, self.db.commands, self.db.keys, self.db.outbox))
        self.old_enqueues = self.db.enqueues
        return self
    def __exit__(self, kind, value, trace):
        failed_commit = self.db.fail_commit_after_enqueue and self.db.enqueues > self.old_enqueues
        if kind or failed_commit:
            self.db.context, self.db.commands, self.db.keys, self.db.outbox = self.before
        if self.locked: self.db.locks -= 1
        self.db.open -= 1
        if failed_commit: raise RuntimeError("synthetic commit uncertainty")
    def cursor(self): return Cursor(self)

class Cursor:
    def __init__(self, conn): self.connection, self.db, self.rows = conn, conn.db, []
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, query, values=None):
        values = values or {}; query = " ".join(query.split()).lower(); self.db.queries.append(query)
        if query.startswith("select t.thread_id,b.telegram_chat_id"):
            assert values["binding"] == "OWNER" and "limit 2" in query
            self.rows = [("THREAD", "10", copy.deepcopy(self.db.context["scheduled_reads_v1"]), copy.deepcopy(self.db.context["pending_follow_ups"]), self.db.now, copy.deepcopy(self.db.context))]
        elif query.startswith("select goal_id,title,status,priority"):
            assert "goal_id=any" in query and "limit 101" in query
            self.rows = [row for row in self.db.goals if row[0] in values["goals"] and row[2] == "active"]
        elif query.startswith("select b.telegram_chat_id,coalesce"):
            assert values == {"thread": "THREAD", "binding": "OWNER"} and "for update of t" in query
            self.rows = [("10", copy.deepcopy(self.db.context["scheduled_reads_v1"]))]
        elif query.startswith("select clock_timestamp(),lease_until,cycle_deadline_at"):
            assert values["lease"] == self.db.lease["lease_id"] and values["generation"] == self.db.lease["generation"]
            self.rows = [(self.db.now, self.db.lease_until, self.db.deadline)]
        elif query.startswith("select event_type,status,payload_json"):
            rows=[row for row in self.db.outbox.values() if row["idempotency_key"]==values["key"]]
            self.rows=[(row["event_type"],row["status"],row["payload"]["binding_id"],row["payload"]["thread_id"],row["payload"]["brief_slot"]) for row in rows]
        elif query == "select clock_timestamp()": self.rows = [(self.db.now,)]
        elif query.startswith("update public.charlie_conversation_threads"):
            assert self.connection.locked and "jsonb_set" in query and "clock_timestamp()" in query and "lease_id" in query
            if self.db.current():
                self.db.context["scheduled_reads_v1"] = json.loads(values["entries"]); self.rows = [("THREAD",)]
            else: self.rows = []
        elif query.startswith("update public.charlie_control_commands"):
            assert self.connection.locked and "cycle_deadline_at>clock_timestamp()" in query
            row = self.db.commands[values["command"]]
            if self.db.current() and row["status"] == "authorized":
                row.update(status=values["status"], result=json.loads(values["result"])); self.rows = [(values["command"],)]
            else: self.rows = []
        else: raise AssertionError("Unexpected SQL in pure test: " + query)
    def fetchone(self): return self.rows.pop(0) if self.rows else None
    def fetchall(self): rows, self.rows = self.rows, []; return rows

class Store:
    def __init__(self, db): self.db = db
    def _ceo_command_guard(self, cursor, lease):
        assert cursor.db is self.db and self.db.open == 1
        if lease != self.db.lease or not self.db.current(): raise ValueError("current fence denied")
        if not cursor.connection.locked:
            cursor.connection.locked = True; self.db.locks += 1
        return copy.deepcopy(self.db.contract)
    def _ceo_private_read_key(self, lease, capability, resource_id, goal_id, subject_sha256):
        value = {"binding_id": lease["binding_id"], "capability": capability, "resource_id": resource_id,
                 "goal_id": goal_id, "subject_sha256": subject_sha256}
        return "ceo-private:" + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    def authorize_and_record_ceo_private_read(self, cursor, lease, *, capability, resource_id, goal_id, idempotency_key, subject_sha256):
        contract = self._ceo_command_guard(cursor, lease); scope = contract["scope"]
        if (capability not in scope["allowed_capabilities"] or resource_id not in scope["allowed_resource_ids"]
                or goal_id not in scope["allowed_goal_ids"] or not any(row[0] == goal_id and row[2] == "active" for row in self.db.goals)
                or (capability == "private_ceo_notify" and self.db.reject_notify)):
            return {"allowed": False, "created": False}
        assert idempotency_key == self._ceo_private_read_key(lease, capability, resource_id, goal_id, subject_sha256)
        identifier = "CMD-" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:20].upper()
        created = identifier not in self.db.commands
        if created:
            self.db.commands[identifier] = {"lease": copy.deepcopy(lease), "capability": capability, "resource_id": resource_id,
                "goal_id": goal_id, "subject_sha256": subject_sha256, "status": "authorized"}
        self.db.keys[idempotency_key] = identifier
        return {"allowed": True, "created": created, "command_id": identifier, "policy_id": contract["policy_id"],
                "model_cost": "0", "model_calls_forbidden": True}
    def verify_ceo_private_read(self, cursor, lease, command_id, *, expected_capability=None, expected_resource_id=None, expected_subject_sha256=None):
        self._ceo_command_guard(cursor, lease)
        row = self.db.commands.get(command_id)
        allowed = bool(row and row["lease"] == lease and row["status"] == "authorized"
            and row["capability"] == expected_capability and row["resource_id"] == expected_resource_id
            and row["subject_sha256"] == expected_subject_sha256)
        return {"allowed": allowed}
    def private_ceo_subject_sha256(self, event_type, payload):
        payload = {key: value for key, value in payload.items() if key != "command_id"}
        return hashlib.sha256(json.dumps({"event_type": event_type, "payload": payload}, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    def enqueue_private_ceo_outbox(self, cursor, lease, *, event_type, idempotency_key, payload, notification_command_id):
        self._ceo_command_guard(cursor, lease)
        assert event_type in ("private_ceo_brief", "private_ceo_follow_up", "private_ceo_weekly_review")
        assert payload["command_id"] == notification_command_id
        command = self.db.commands[notification_command_id]
        assert command["capability"] == "private_ceo_notify" and command["subject_sha256"] == self.private_ceo_subject_sha256(event_type, payload)
        identifier = "OUT-" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:20].upper()
        created = identifier not in self.db.outbox
        if created:
            self.db.outbox[identifier] = {"event_type": event_type, "payload": copy.deepcopy(payload), "status": "ceo_pending", "idempotency_key": idempotency_key}
            self.db.enqueues += 1
        if self.db.expire_on_enqueue: self.db.now = self.db.deadline + timedelta(microseconds=1)
        return {"success": True, "allowed": True, "created": created, "status": "created" if created else "duplicate", "outbox_id": identifier}

class Guard:
    def __init__(self, db): self.db, self.calls = db, 0
    def __call__(self): self.calls += 1; return self.db.current()
    def remaining_seconds(self): return max(0, (self.db.deadline-self.db.now).total_seconds())

class HostedWorkTests(unittest.TestCase):
    def run_work(self, db, *, on_tool=None, sweep_due=True, contract=None):
        import modules.charlie as package
        store, guard = Store(db), Guard(db)
        def tool(kind, args, context=None):
            self.assertEqual((db.open, db.locks), (0, 0), "No transaction/lock across source work")
            self.assertEqual(context["binding_id"], "OWNER")
            db.source_calls.append((kind, copy.deepcopy(args)))
            db.source_contexts.append(dict(context))
            if on_tool: on_tool(kind, args, db)
            return {"success": True, "summary": "Fresh retained read-only findings; coverage remains incomplete."}, 200
        def portfolio_fixture(_store, lease, policy, snapshot, current_guard, db_args):
            # This file owns followup/cadence transactions. Portfolio dispatch is
            # independently exercised by test_charlie_ceo_executive_loop.
            # Its bounded fixture reports incomplete coverage, never a business outcome.
            portfolio = executive.reconcile_ceo_portfolio(snapshot["goals"], snapshot["commitments"], [],
                observed_at=snapshot["observed_at"].isoformat(), scope_complete=False)
            portfolio.update(policy_id=policy["policy_id"], scope_sha256=policy["scope_sha256"],
                goal_source_sha256=snapshot["goal_source_sha256"])
            snapshot["portfolio"] = portfolio
            return portfolio, {"success": True, "counts": {}, "private_read_count": 0}
        with patch.object(package, "executive_store", store, create=True), patch.object(work, "_ceo_connection", lambda _db: db.connect()), patch.object(work, "_ceo_reconcile_portfolio", portfolio_fixture), patch.object(executive, "execute_private_tool", tool), patch.object(executive, "budgeted_urlopen", side_effect=AssertionError("No hosted model calls")), patch.object(executive, "private_policy", side_effect=AssertionError("No autonomous model/env policy lookup")):
            result = work.run_ceo_work(db.lease, copy.deepcopy(db.contract if contract is None else contract), guard=guard, sweep_due=sweep_due, db={"database_url": "synthetic-only"})
        # Check required ownership outside product exception handling.
        for context in db.source_contexts:
            self.assertEqual(context["binding_id"], "OWNER")
            self.assertEqual(context["ceo_worker_lease"], db.lease)
            self.assertEqual(context["ceo_read_scope"], db.contract["scope"])
            self.assertTrue(context["model_calls_forbidden"])
            self.assertIn(context["ceo_read_command_id"], db.commands)
        return result
    def test_default_activation_refuses_before_connection(self):
        db = Database(); contract = copy.deepcopy(db.contract); contract["activated_at"] = None
        result = self.run_work(db, contract=contract)
        self.assertFalse(result["success"]); self.assertEqual(db.queries, []); self.assertEqual(db.commands, {})
    def test_pure_cadence_current_window_timezone_and_activation(self):
        monday = datetime(2026,12,21,5,5,tzinfo=timezone.utc)
        slot = work._ceo_cadence_slot(monday, monday-timedelta(hours=1))
        self.assertEqual((slot["event_type"],slot["cadence"]), ("private_ceo_weekly_review","weekly"))
        self.assertEqual(slot["brief_slot"], "2026-12-21T07:00:00+02:00")
        self.assertIsNone(work._ceo_cadence_slot(monday, None))
        self.assertIsNone(work._ceo_cadence_slot(monday.replace(tzinfo=None), monday))
        self.assertIsNone(work._ceo_cadence_slot(monday, monday))
        self.assertIsNone(work._ceo_cadence_slot(monday+timedelta(minutes=10), monday-timedelta(hours=1)))
    def test_evening_is_daily_and_never_queues_missed_morning(self):
        now = datetime(2026,12,21,15,35,tzinfo=timezone.utc)
        slot = work._ceo_cadence_slot(now, now-timedelta(hours=1))
        self.assertEqual(slot["event_type"], "private_ceo_brief"); self.assertIn("T17:30:",slot["brief_slot"])
    def test_followup_claim_read_final_queue_preserves_target_and_context(self):
        db=Database(items=[item()]); result=self.run_work(db)
        self.assertTrue(result["success"]); self.assertEqual(db.source_calls, [("read_admin_work_item", {"work_item_id":"AWI-A"})])
        entry=db.context["scheduled_reads_v1"][0]
        self.assertEqual(entry["status"],"queued"); self.assertEqual(entry["claimed_lease"], db.lease)
        self.assertIn("claimed_lease_until",entry); self.assertIn("claimed_cycle_deadline_at",entry)
        self.assertEqual(db.commands[entry["read_command_id"]]["status"],"succeeded")
        self.assertEqual(db.commands[entry["command_id"]]["status"],"authorized")
        self.assertEqual(db.outbox[entry["outbox_id"]]["status"],"ceo_pending")
        self.assertEqual(db.context["unrelated"],"preserve"); self.assertNotIn("completed_at",entry)
    def test_duplicate_tick_never_repeats_source_or_queue(self):
        db=Database(items=[item()]); self.run_work(db); self.run_work(db)
        self.assertEqual(len(db.source_calls),1); self.assertEqual(len(db.outbox),1)
    def test_multi_goal_without_explicit_target_is_held(self):
        db=Database(items=[item()]); db.contract["scope"]["allowed_goal_ids"].append("GOAL-B"); db.goals.append(("GOAL-B","Other","active",1,"Other approved objective","administration",["Other verified result"],[]))
        self.run_work(db); self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"held"); self.assertEqual(db.source_calls,[])
    def test_explicit_goal_must_be_current_scoped(self):
        db=Database(items=[item(goal="UNAPPROVED")]); self.run_work(db)
        self.assertEqual(db.source_calls,[]); self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"held")
    def test_unknown_read_type_is_not_globally_adopted(self):
        value=item(); value["read_spec"]={"intent_type":"read_core_status","args":{},"subject":{"type":"core"}}
        db=Database(items=[value]); self.run_work(db); self.assertEqual(db.source_calls,[]); self.assertEqual(db.outbox,{})
    def test_changed_exact_target_is_held(self):
        value=item(); value["read_spec"]["subject"]["work_item_id"]="AWI-B"
        db=Database(items=[value]); self.run_work(db); self.assertEqual(db.source_calls,[])
    def test_claim_commits_before_expensive_read(self):
        db=Database(items=[item()])
        def inspect(kind,args,actual):
            entry=actual.context["scheduled_reads_v1"][0]
            self.assertEqual(entry["status"],"claimed"); self.assertEqual(actual.commands[entry["read_command_id"]]["status"],"authorized")
        self.run_work(db,on_tool=inspect)
    def test_final_notification_denial_rolls_back_queue_not_initial_claim(self):
        db=Database(items=[item()]); db.reject_notify=True; result=self.run_work(db)
        self.assertFalse(result["success"]); self.assertEqual(db.outbox,{})
        self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"claimed")
        self.run_work(db); self.assertEqual(len(db.source_calls),1)
    def test_unknown_final_commit_never_replays_source(self):
        db=Database(items=[item()]); db.fail_commit_after_enqueue=True
        result=self.run_work(db); self.assertFalse(result["success"]); self.assertEqual(db.outbox,{})
        self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"claimed")
        self.run_work(db); self.assertEqual(len(db.source_calls),1)
    def test_stale_expired_claim_is_held_without_new_read(self):
        value=item(); value.update(status="claimed",read_command_id="OLD",claimed_lease={"generation":0}, claimed_lease_until=(BASE_NOW-timedelta(seconds=1)).isoformat())
        db=Database(items=[value]); self.run_work(db)
        self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"held")
        self.assertEqual(db.context["scheduled_reads_v1"][0]["hold_reason"],"outcome_unknown"); self.assertEqual(db.source_calls,[])
    def test_unexpired_old_claim_is_not_reset_or_replayed(self):
        value=item(); value.update(status="claimed",claimed_lease={"generation":0},claimed_lease_until=(BASE_NOW+timedelta(seconds=30)).isoformat())
        db=Database(items=[value]); self.run_work(db); self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"claimed"); self.assertEqual(db.source_calls,[])
    def test_two_source_limit_and_thirty_second_start_threshold(self):
        db=Database(items=[item("A"),item("B"),item("C")]); self.run_work(db)
        self.assertEqual(len(db.source_calls),2); self.assertEqual(db.context["scheduled_reads_v1"][2]["status"],"pending")
        low=Database(items=[item()]); low.deadline=low.now+timedelta(seconds=29)
        self.run_work(low); self.assertEqual(low.source_calls,[]); self.assertEqual(low.commands,{})
    def test_guard_loss_after_read_suppresses_final_effects(self):
        db=Database(items=[item()]); result=self.run_work(db,on_tool=lambda k,a,value:setattr(value,"revoked",True))
        self.assertEqual(db.outbox,{}); self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"claimed")
    def test_fresh_final_sql_deadline_fence_rolls_back(self):
        db=Database(items=[item()]); db.expire_on_enqueue=True; result=self.run_work(db)
        self.assertFalse(result["success"]); self.assertEqual(db.outbox,{})
        self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"claimed")
    def test_legacy_api_refuses_without_db_and_legacy_rows_are_preserved(self):
        with patch.object(work,"_connect",side_effect=AssertionError("No unfenced DB")):
            result,code=work.queue_due_private_followups()
        self.assertEqual(code,200); self.assertEqual(result["status"],"private_followups_hosted_owner_required")
        db=Database(); db.context["pending_follow_ups"]=[{"status":"pending","request":"old"}]
        before=copy.deepcopy(db.context["pending_follow_ups"]); self.run_work(db)
        self.assertEqual(db.context["pending_follow_ups"],before); self.assertEqual(db.source_calls,[])
    def test_monday_combined_and_daily_cadence_queue_once_no_models(self):
        monday=datetime(2026,12,21,5,5,tzinfo=timezone.utc); db=Database(now=monday)
        result=self.run_work(db); self.assertTrue(result["success"])
        self.assertEqual(len(db.source_calls),2); self.assertEqual(len(db.outbox),1)
        row=next(iter(db.outbox.values())); self.assertEqual(row["event_type"],"private_ceo_weekly_review")
        self.assertEqual(row["payload"]["cadence"],"weekly"); self.assertIn("weekly review and morning brief",row["payload"]["private_text"])
        self.run_work(db); self.assertEqual(len(db.source_calls),2); self.assertEqual(len(db.outbox),1)
    def test_no_catchup_before_activation_or_outside_slot(self):
        monday=datetime(2026,12,21,5,5,tzinfo=timezone.utc)
        db=Database(now=monday); db.contract["activated_at"]=monday.isoformat(); self.run_work(db); self.assertEqual(db.source_calls,[])
        late=Database(now=monday+timedelta(minutes=20)); self.run_work(late); self.assertEqual(late.source_calls,[])
    def test_deterministic_composer_skips_policy_secret_and_model_path(self):
        with patch.object(executive,"private_policy",side_effect=AssertionError("No env lookup")), patch.object(executive,"budgeted_urlopen",side_effect=AssertionError("No POST")):
            reply=executive.compose_executive_reply({"intent_type":"read_email_admin"},[{"success":True,"result":{"summary":"Retained evidence"}}],allow_model=False)
        self.assertEqual(reply,"Retained evidence")
    def test_actual_step_checks_remaining_budget_after_pre_guard(self):
        db=Database(); db.deadline=db.now+timedelta(seconds=29); guard=Guard(db)
        with patch.object(executive,"execute_private_tool",side_effect=AssertionError("No short-window read")):
            result,code=executive._execute_step({"intent_type":"read_email_admin","args":{}},{},"CMD",None,None,guard=guard,minimum_remaining_seconds=30)
        self.assertEqual(code,409); self.assertEqual(result["status"],"executive_read_budget_held")

    def test_guard_loss_suppresses_post_read_side_effect_hooks(self):
        db=Database(); guard=Guard(db)
        plan=executive.build_executive_plan("Read",{"type":"read_email_admin","args":{}},{},exact_read=True)
        events=[]; recorded=[]
        def source(*args,**kwargs):
            db.revoked=True
            return {"success":True},200
        with patch.object(executive,"execute_private_tool",source):
            result=executive.run_executive_plan(plan,"CMD",guard=guard,event_sink=lambda kind,data:events.append(kind),recorder=lambda *args,**kwargs:recorded.append(args))
        self.assertEqual(events,["capability_started"])
        self.assertEqual(recorded,[])
        self.assertFalse(result[0]["success"])
    def test_malformed_explicit_goal_is_held_without_stopping_other_due_work(self):
        bad=item("BAD"); bad["goal_id"]={"not":"an identity"}
        db=Database(items=[bad,item("GOOD")]); result=self.run_work(db)
        self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"held")
        self.assertEqual(db.context["scheduled_reads_v1"][1]["status"],"queued")

    def test_existing_read_command_with_pending_entry_is_held_not_replayed(self):
        db=Database(items=[item()]); db.fail_commit_after_enqueue=True
        self.run_work(db)
        db.context["scheduled_reads_v1"][0]=item()  # A stale writer must not turn a spent read into eligibility.
        db.fail_commit_after_enqueue=False
        self.run_work(db)
        self.assertEqual(len(db.source_calls),1)
        self.assertEqual(db.context["scheduled_reads_v1"][0]["status"],"held")
        self.assertEqual(db.context["scheduled_reads_v1"][0]["hold_reason"],"outcome_unknown")
    def test_unknown_cadence_attempt_is_visible_and_never_rereads(self):
        monday=datetime(2026,12,21,5,5,tzinfo=timezone.utc); db=Database(now=monday)
        db.fail_commit_after_enqueue=True
        first=self.run_work(db)
        self.assertFalse(first["success"]); self.assertEqual(len(db.source_calls),2); self.assertEqual(db.outbox,{})
        db.fail_commit_after_enqueue=False
        second=self.run_work(db)
        self.assertFalse(second["success"]); self.assertEqual(second["counts"]["failed_count"],1)
        self.assertEqual(len(db.source_calls),2); self.assertEqual(db.outbox,{})

if __name__ == "__main__": unittest.main(verbosity=2)
