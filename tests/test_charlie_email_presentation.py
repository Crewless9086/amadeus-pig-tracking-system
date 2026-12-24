"""Actual repository presentation ASTs with synthetic cursor and sender; no application imports."""
import ast
import copy
import hashlib
import json
import re
import sys
import types
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MAILBOX = "charlnieuwendyk@gmail.com"
SHA = "a" * 64
AWI = "AWI-" + "A" * 20
NOW = datetime(2030, 1, 2, 3, 4, 5, 6000, timezone.utc)
PURE = {"_email_one_line", "email_feedback_version", "email_feedback_items", "email_feedback_keyboard",
        "_email_presentation", "render_email_card", "_json", "_queue", "email_brief", "queue_morning_brief", "save_assessment", "finish_page", "_email_material", "_queue_email_item"}


# Legacy display fixtures have no owner assertions; real projection joins are
# exercised by test_charlie_email_feedback_projection.
def setUpModule():
    global _projection_patch
    _projection_patch = patch.dict(sys.modules, {"modules.charlie.admin_work": types.SimpleNamespace(
        project_email_owner_feedback=lambda cursor, binding, ids: {}, _email_ids=lambda ids:sorted(ids),
        email_assessment_baseline=lambda *a,**k:None)})
    _projection_patch.start()


def tearDownModule():
    _projection_patch.stop()


class GmailError(Exception):
    pass


def stable_id(prefix, *parts):
    return prefix + "-" + hashlib.sha256(":".join(str(p or "") for p in parts).encode()).hexdigest()[:20].upper()


def load(name, selected, extra=None):
    tree = ast.parse((ROOT / "modules" / "charlie" / name).read_bytes())
    nodes = [n for n in tree.body if (isinstance(n,ast.FunctionDef) and n.name in selected)
             or (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id.startswith("EMAIL_") for t in n.targets))]
    assert {n.name for n in nodes if isinstance(n,ast.FunctionDef)} == selected
    ns = dict(hashlib=hashlib, json=json, re=re, datetime=datetime, timezone=timezone,
              MAILBOX=MAILBOX, SCOPE="https://www.googleapis.com/auth/gmail.readonly", GmailError=GmailError, stable_id=stable_id)
    ns.update(extra or {})
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT / "modules" / "charlie" / name), "exec"), ns)
    return ns


class Cursor:
    def __init__(self, rows=None):
        self.calls = []
        self.rows = rows
        self.retained = False
        self.current_work = ("waiting_external", NOW, "RUN-CANONICAL")
        self.value = None
        self.assessment = None
        self.connection = ("connected", NOW, NOW, NOW, "", {"remaining": "More pages pending"})
        self.counts = None
        self.total = None
        self.assessed_total = None
        self.source_statuses = None
        self.held = 0

    def execute(self, sql, params):
        self.calls.append((sql, params))
        if "select status,source_sha256,work_item_id" in sql:
            self.value = ("pending", "old", None)
        elif "select thread_id from public.charlie_conversation_threads" in sql:
            self.value = ("CONVERSATION",)
        elif "insert into public.charlie_conversation_messages" in sql:
            self.value = ("SOURCE-NEW",)
        elif "select s.thread_id,s.source_sha256,s.assessment" in sql:
            self.value = ("T",SHA,self.assessment,*self.current_work,"title", "next",None,str(NOW.timestamp()))
        elif "returning execution_id" in sql:
            self.value = ("TOOL-NEW",)
        elif "select status,updated_at,worker_run_id" in sql:
            assert self.retained
            self.value = self.current_work
        elif "update public.charlie_email_sources set latest_message_id" in sql:
            self.assessment = json.loads(params[4])
        elif "select status,last_started_at" in sql:
            self.value = self.connection
        elif "select status,count(*)" in sql:
            self.value = self.counts if self.counts is not None else [("assessed", len(self.rows or []))]
        elif "select w.work_item_id,w.title" in sql:
            self.value = [row for row, status in zip(self.rows or [], self.source_statuses or ["assessed"] * len(self.rows or []))
                          if status == "assessed"][:5] if "s.status='assessed'" in sql else self.rows
        elif "select count(*),count(*) filter" in sql:
            assert "filter (where s.status='assessed')" in sql
            assert "where s.binding_id=%s and w.status not in ('done','cancelled')" in sql
            total = len(self.rows or []) if self.total is None else self.total
            assessed = (self.source_statuses or ["assessed"] * len(self.rows or [])).count("assessed") if self.assessed_total is None else self.assessed_total
            self.value = (total, assessed)
        elif "select count(*) from public.charlie_notification_outbox" in sql:
            self.value = (self.held,)

    def fetchone(self):
        return self.value

    def fetchall(self):
        return self.value


def transaction(cursor):
    @contextmanager
    def tx(**kwargs):
        yield cursor
    return tx


def descriptor(ns, work=AWI, sha=SHA):
    return {"work_item_id": work, "source_sha256": sha,
            "version": ns["email_feedback_version"]("OWNER", work, sha, "waiting_owner", NOW, "RUN")}


class PresentationTests(unittest.TestCase):
    def setUp(self):
        self.ns = load("email_store.py", PURE)

    def test_exact_version_recipe_iso_and_all_six_fields(self):
        args = ["OWNER", AWI, SHA, "waiting_owner", NOW, None]
        material = ["OWNER", AWI, SHA, "waiting_owner", NOW.isoformat(), ""]
        expected = hashlib.sha256(json.dumps(material, ensure_ascii=False, allow_nan=False,
            separators=(",", ":")).encode()).hexdigest()[:12].upper()
        self.assertEqual(self.ns["email_feedback_version"](*args), expected)
        self.assertEqual(self.ns["email_feedback_version"](*args[:4], NOW.isoformat(), None), expected)
        for index in range(6):
            changed = list(args); changed[index] = str(changed[index]) + "changed"
            self.assertNotEqual(self.ns["email_feedback_version"](*changed), expected)

    def test_descriptors_are_exact_copies_and_reject_arbitrary_or_duplicate_data(self):
        item = descriptor(self.ns)
        actual = self.ns["email_feedback_items"]([item])
        self.assertEqual(actual, [item]); self.assertIsNot(actual[0], item)
        for value in ({}, [dict(item, text="mail")], [dict(item, work_item_id="arbitrary")],
                      [item, item], [dict(item, version="lowercase")], [item] * 6):
            with self.assertRaises(ValueError): self.ns["email_feedback_items"](value)
        self.assertEqual(self.ns["email_feedback_items"](None), [])

    def test_fixed_keyboard_single_multiple_and_byte_limit(self):
        first = descriptor(self.ns)
        one = self.ns["email_feedback_keyboard"]([first])["inline_keyboard"]
        self.assertEqual([[x["text"] for x in row] for row in one], [["Details", "Useful"], ["Not relevant", "Add feedback"]])
        items = [descriptor(self.ns, "AWI-" + str(i) * 20) for i in range(1, 6)]
        rows = self.ns["email_feedback_keyboard"](items)["inline_keyboard"]
        self.assertEqual(len(rows), 5)
        for number, row in enumerate(rows, 1):
            self.assertTrue(all(b["text"].startswith(str(number) + " ") for b in row))
            self.assertEqual([b["callback_data"].rsplit(":", 1)[1] for b in row], ["details", "note"])
            self.assertTrue(all(len(b["callback_data"].encode()) <= 64 for b in row))

    def test_card_source_labels_sanitization_and_explicit_budget(self):
        item = dict(sender="Supplier\r\n\x00Fake From", subject="A\u202e subject", summary="Summary " * 1000,
                    next_action="Review " * 1000, due_at="2030-01-03T08:00:00+02:00",
                    source_url="https://mail.google.com/private", work_item_id=AWI, title="NOT ORIGINAL SUBJECT")
        text = self.ns["render_email_card"](item)
        self.assertTrue(text.startswith("EMAIL\nFrom: Supplier Fake From\nSubject: A subject"))
        self.assertIn("\n\nSummary: ", text); self.assertIn("\n\nSuggested next step: ", text)
        self.assertLessEqual(len(text), 3900)
        self.assertNotIn("https://", text); self.assertNotIn(AWI, text); self.assertNotIn("NOT ORIGINAL SUBJECT", text)
        summary = text.split("Summary: ", 1)[1].split("\n", 1)[0]
        next_action = text.split("Suggested next step: ", 1)[1].split("\n", 1)[0]
        self.assertLessEqual(len(summary), 600); self.assertLessEqual(len(next_action), 400)
        self.assertTrue(summary.endswith("…")); self.assertNotIn("\ufffd", text)

    def test_excerpt_prefers_word_or_sentence_boundary(self):
        text = self.ns["_email_one_line"]("First complete thought. Then a very long description follows for review.", 40)
        self.assertEqual(text, "First complete thought.…")
        long_word = self.ns["_email_one_line"]("x" * 100, 30)
        self.assertEqual(len(long_word), 30); self.assertTrue(long_word.endswith("…"))

    def test_missing_fields_never_invent_sender_or_original_subject(self):
        text = self.ns["render_email_card"]({"title": "A model-generated task title"})
        self.assertIn("From: Sender not retained", text)
        self.assertIn("Subject: Subject not retained", text)
        self.assertNotIn("model-generated", text)

    def row(self, index, presentation=True, large=False):
        meta = {"version": "email_presentation_v1", "sender": "Supplier " + str(index),
                "subject": "Original subject " + str(index), "message_id": "m" + str(index)}
        value = {"summary": "Summary " * (1000 if large else 1)}
        if presentation: value["presentation"] = meta
        return ("AWI-" + str(index) * 20, "MODEL TITLE", "waiting_owner", "Review " * (1000 if large else 1),
                "thread" + str(index), NOW, SHA, value, NOW, "RUN")

    def test_digest_source_fields_fallback_numbering_urls_internal_only_and_query_bounds(self):
        cursor = Cursor([self.row(1), self.row(2, presentation=False)])
        self.ns["transaction"] = transaction(cursor)
        brief = self.ns["email_brief"]("OWNER")
        self.assertIn("EMAIL 1\nFrom: Supplier 1\nSubject: Original subject 1", brief["summary"])
        self.assertIn("EMAIL 2\nFrom: Sender not retained\nSubject: Subject not retained", brief["summary"])
        self.assertNotIn("MODEL TITLE", brief["summary"]); self.assertNotIn("https://", brief["summary"])
        self.assertTrue(brief["items"][0]["source_url"].startswith("https://mail.google.com/"))
        self.assertEqual(len(brief["email_items"]), 2)
        self.assertTrue(brief["reply_markup"]["inline_keyboard"][1][0]["text"].startswith("2 "))
        query = next(sql for sql, _ in cursor.calls if "select w.work_item_id,w.title" in sql)
        self.assertIn("s.source_sha256,s.assessment,w.updated_at,w.worker_run_id", query)
        self.assertIn("w.binding_id=s.binding_id", query); self.assertIn("limit 5", query)
        self.assertEqual(next(params for sql, params in cursor.calls if sql == query), ("OWNER",))

    def test_five_maximum_length_digest_cards_fit_without_silent_card_loss(self):
        rows = []
        for i in range(1, 6):
            row = list(self.row(i, large=True))
            row[7]["presentation"]["sender"] = "S" * 160
            row[7]["presentation"]["subject"] = "X" * 240
            row[5] = "D" * 100
            rows.append(tuple(row))
        cursor = Cursor(rows)
        cursor.connection = ("C" * 80, NOW, NOW, NOW, "E" * 200, {"remaining": "R" * 1000})
        cursor.counts = [(kind, 9223372036854775807) for kind in ("assessed", "pending", "held")]
        cursor.total = 9223372036854775807; cursor.assessed_total = cursor.total - 1; cursor.held = 9223372036854775807
        self.ns["transaction"] = transaction(cursor)
        brief = self.ns["email_brief"]("OWNER")
        self.assertLessEqual(len(brief["summary"]), 3900)
        self.assertEqual(len(brief["email_items"]), 5)
        for i in range(1, 6): self.assertEqual(brief["summary"].count("EMAIL " + str(i) + "\n"), 1)
        self.assertIn("more items remain", brief["summary"]); self.assertIn("Connector issue:", brief["summary"])

    def test_invalid_source_descriptor_does_not_misnumber_feedback(self):
        bad = list(self.row(1)); bad[6] = None
        cursor = Cursor([tuple(bad), self.row(2)])
        self.ns["transaction"] = transaction(cursor)
        brief = self.ns["email_brief"]("OWNER")
        self.assertEqual(brief["email_items"], []); self.assertIsNone(brief["reply_markup"])
        self.assertIn("EMAIL 2", brief["summary"])

    def test_queue_morning_rejects_caller_cards_without_fresh_canonical_state(self):
        cursor=Cursor();self.ns["transaction"]=transaction(cursor)
        self.ns["_email_connection_state"]=lambda *a,**k:{"current":False}
        items=[descriptor(self.ns)]
        result=self.ns["queue_morning_brief"]("OWNER","2030-01-02","caller text",email_items=items)
        self.assertEqual(result["queued"],0);self.assertEqual(cursor.calls,[])
        self.ns["_queue"](cursor,"OWNER","HEALTH","Consent link: https://owner/connect","private_email_admin")
        params=cursor.calls[-1][1]
        self.assertEqual(json.loads(params[4]),[]);self.assertIsNone(json.loads(params[5]))

    def test_urgent_uses_actual_latest_headers_and_postretain_version_preserves_packet(self):
        cursor = Cursor(); self.ns["transaction"] = transaction(cursor)
        leases = []; self.ns["_require_lease"] = lambda *a: leases.append(a[1:])
        snapshot = {"mailbox": MAILBOX, "thread_id": "T", "latest_message_id": "m2", "source_sha256": SHA,
                    "gmail_url": "https://mail.google.com/private", "messages": [
                        {"message_id": "m1", "from": "Earlier", "subject": "Earlier", "internal_date": 1,"outbound":False},
                        {"message_id": "m2", "from": "Actual\nSender", "subject": "Actual subject", "internal_date": 2,"outbound":False}]}
        assessment = {"disposition": "action_needed", "title": "MODEL TITLE", "summary": "Retained summary",
                      "next_action": "Review quote", "urgent": True, "due_at": None,
                      "evidence_message_ids": ["m2"], "confidence": .99}
        packet = {"success": True, "agent": {"agent_id": "charlie-admin", "evidence_sufficient": True},
                  "sources": [{"mailbox": MAILBOX, "thread_id": "T", "sha256": SHA}], "assessment": assessment}
        original = copy.deepcopy(packet)
        agent = types.ModuleType("modules.agents.charlie_admin")
        def validate(a, s):
            self.assertEqual(a, assessment); self.assertNotIn("presentation", a); return a
        agent.validate_assessment = validate
        sync = types.ModuleType("modules.charlie.email_sync"); sync.message_fingerprint = lambda messages: SHA
        admin = types.ModuleType("modules.charlie.admin_work")
        def retain(c, *args): c.retained = True
        admin.retain_email_assessment = retain
        admin.email_assessment_baseline=lambda *a,**k:None
        admin._email_ids=lambda ids:sorted(ids)
        admin.project_email_owner_feedback=lambda *a,**k:{}
        modules = {"modules": types.ModuleType("modules"), "modules.agents": types.ModuleType("modules.agents"),
                   "modules.charlie": types.ModuleType("modules.charlie"), "modules.agents.charlie_admin": agent,
                   "modules.charlie.email_sync": sync, "modules.charlie.admin_work": admin}
        with patch.dict(sys.modules, modules): result = self.ns["save_assessment"]("OWNER", "LEASE", snapshot, packet)
        self.assertEqual(packet, original); self.assertEqual(len(leases), 2)
        self.assertEqual(cursor.assessment["presentation"], {"version": "email_presentation_v1", "sender": "Actual Sender", "subject": "Actual subject", "message_id": "m2"})
        self.assertEqual(cursor.assessment["summary"], assessment["summary"])
        queued = next(params for sql, params in cursor.calls if "insert into public.charlie_notification_outbox" in sql)
        self.assertIn("From: Actual Sender\nSubject: Actual subject", queued[3]); self.assertNotIn("https://", queued[3])
        self.assertNotIn("MODEL TITLE", queued[3]); self.assertNotIn(result["work_item_id"], queued[3])
        desc = json.loads(queued[4])[0]
        self.assertEqual(desc["version"], self.ns["email_feedback_version"]("OWNER", result["work_item_id"], SHA, *cursor.current_work))


class DeliveryTests(unittest.TestCase):
    def fixture(self, payload, active=True, ready=True):
        ns = load("email_store.py", PURE)
        state = types.SimpleNamespace(sent=[], completed=[], claims=[])
        store = types.SimpleNamespace(owner_binding_active=lambda *a: active,
            email_feedback_items=ns["email_feedback_items"], email_feedback_keyboard=ns["email_feedback_keyboard"],
            email_notification_ready=lambda *args:ready)
        executive = types.ModuleType("modules.charlie.executive_store")
        def claim(**kwargs):
            state.claims.append(kwargs); return {"items": [{"outbox_id":"OUT","payload":payload,
                "expected_attempt":1,"claim_id":"00000000-0000-4000-8000-000000000001"}]},200
        executive.claim_pending_outbox = claim
        executive.complete_outbox = lambda *a, **kw: (state.completed.append((a,kw)) or {"success":True},200)
        private = types.ModuleType("modules.charlie.private_runtime")
        def sender(chat, text, **kwargs):
            state.sent.append((chat, text, kwargs))
            return {"success": True, "telegram_message_id": 9, "telegram_chat_id": "22", "telegram_date": 3}, 200
        private.send_private_telegram_message = sender
        modules = {"modules": types.ModuleType("modules"), "modules.charlie": types.ModuleType("modules.charlie"),
                   "modules.charlie.executive_store": executive, "modules.charlie.private_runtime": private}
        runtime = load("email_runtime.py", {"deliver_email_notifications"},
            dict(store=store, private_policy=lambda env: {"enabled": True, "owner_chat_id": "22"}, configured_binding=lambda env: "OWNER"))
        return ns, state, modules, runtime, private

    def test_valid_markup_rebuilt_not_trusted_and_receipt_path_preserved(self):
        ns = load("email_store.py", PURE); items = [descriptor(ns)]
        payload = {"chat_id": "22", "binding_id": "OWNER", "private_text": "EMAIL", "email_items": items,
                   "reply_markup": {"inline_keyboard": [[{"text": "forged", "callback_data": "arbitrary"}]]}}
        ns, state, modules, runtime, _ = self.fixture(payload)
        with patch.dict(sys.modules, modules): result = runtime["deliver_email_notifications"](environ={})
        self.assertEqual(state.sent[0][2]["reply_markup"], ns["email_feedback_keyboard"](items))
        self.assertEqual(state.claims, [{"limit":3,"event_types":("private_email_admin","private_email_brief"),"owner_chat_id":"22"}])
        self.assertTrue(result["items"][0]["provider_accepted"])
        self.assertEqual(state.completed[0][1]["delivery_receipt"], {"telegram_message_id": 9, "telegram_chat_id": "22", "telegram_date": 3})

    def test_current_health_sender_has_no_markup_keyword(self):
        payload = {"chat_id": "22", "binding_id": "OWNER", "private_text": "Open https://owner/connect"}
        _, state, modules, runtime, private = self.fixture(payload)
        def legacy(chat, text, *, environ):
            state.sent.append((chat, text)); return {"success": True, "telegram_message_id": 1, "telegram_chat_id": "22", "telegram_date": 2}, 200
        private.send_private_telegram_message = legacy
        with patch.dict(sys.modules, modules): runtime["deliver_email_notifications"](environ={})
        self.assertEqual(state.sent, [("22", "Open https://owner/connect")])

    def test_invalid_descriptor_holds_without_send_or_retry(self):
        payload = {"chat_id": "22", "binding_id": "OWNER", "private_text": "EMAIL", "email_items": [{"callback": "arbitrary"}]}
        _, state, modules, runtime, _ = self.fixture(payload)
        with patch.dict(sys.modules, modules): result = runtime["deliver_email_notifications"](environ={})
        self.assertEqual(state.sent, []); self.assertEqual(len(state.claims), 1)
        self.assertFalse(state.completed[0][1]["uncertain"])
        self.assertEqual(state.completed[0][1]["expected_attempt"],1)
        self.assertEqual(result["items"][0]["status"],"email_source_not_current_held")

    def test_revoked_owner_still_refuses_before_sender(self):
        payload = {"chat_id": "22", "binding_id": "OWNER", "private_text": "EMAIL"}
        _, state, modules, runtime, _ = self.fixture(payload, active=False)
        with patch.dict(sys.modules, modules): result = runtime["deliver_email_notifications"](environ={})
        self.assertEqual(state.sent, []); self.assertFalse(state.completed[0][1]["uncertain"])
        self.assertEqual(state.completed[0][1]["expected_attempt"],1)
        self.assertEqual(result["items"][0]["status"], "owner_binding_denied")


class PagePresentationTests(unittest.TestCase):
    def fixture(self):
        ns = load("email_store.py", PURE)
        state = types.SimpleNamespace(row={"status": "assessed", "source_sha256": SHA, "hold_reason": "retained",
            "assessment": {"summary": "Original model summary", "next_action": "Original suggestion", "confidence": .99},
            "message_ids": ["m2"], "packet": {"agent": "unchanged evidence"}}, checkpoint_calls=0, leases=[])
        class PageCursor:
            def execute(self, sql, params):
                if "insert into public.charlie_email_sources" in sql:
                    self.last_sql = sql
                    assert "and charlie_email_sources.status='assessed'" in sql
                    assert "jsonb_build_object('presentation',excluded.assessment->'presentation')" in sql
                    assert "else charlie_email_sources.assessment end" in sql
                    same = state.row["source_sha256"] == params[5]
                    if same and state.row["status"] == "assessed":
                        state.row["assessment"]["presentation"] = json.loads(params[7])["presentation"]
                    if not same: state.row["status"] = "pending"; state.row["hold_reason"] = ""
                    state.row["source_sha256"] = params[5]
                    state.row["message_ids"] = sorted(set(state.row["message_ids"] + json.loads(params[6])))
                elif "update app_private.charlie_gmail_connections" in sql:
                    state.checkpoint_calls += 1
                else:
                    raise AssertionError("unexpected page SQL")
        cursor = PageCursor()
        @contextmanager
        def tx(**kwargs):
            prior = copy.deepcopy(state.__dict__)
            try: yield cursor
            except Exception:
                state.__dict__.clear(); state.__dict__.update(prior); raise
        ns["transaction"] = tx
        ns["_require_lease"] = lambda c, binding, lease: state.leases.append((binding, lease))
        sync = types.ModuleType("modules.charlie.email_sync")
        sync.message_fingerprint = lambda messages: SHA if messages[-1]["message_id"] == "m2" else "b" * 64
        modules = {"modules": types.ModuleType("modules"), "modules.charlie": types.ModuleType("modules.charlie"),
                   "modules.charlie.email_sync": sync}
        return ns, state, cursor, modules

    def source(self, mid="m2", sha=SHA):
        return {"mailbox": MAILBOX, "thread_id": "T", "latest_message_id": mid, "source_sha256": sha,
                "messages": [{"message_id": mid, "internal_date": 1, "from": "Actual Sender", "subject": "Actual Subject"}]}

    def page(self, sources):
        return {"threads": sources, "held": [], "checkpoint": {"phase": "history"}, "coverage": {"scope_complete": False}}

    def test_same_sha_assessed_page_only_refreshes_headers_and_changed_sha_remains_pending(self):
        ns, state, cursor, modules = self.fixture()
        old_packet = copy.deepcopy(state.row["packet"])
        with patch.dict(sys.modules, modules): ns["finish_page"]("OWNER", "LEASE", self.page([self.source()]))
        self.assertEqual(state.row["status"], "assessed"); self.assertEqual(state.row["hold_reason"], "retained")
        self.assertEqual(state.row["assessment"]["summary"], "Original model summary")
        self.assertEqual(state.row["assessment"]["presentation"], {"version": "email_presentation_v1", "sender": "Actual Sender", "subject": "Actual Subject", "message_id": "m2"})
        self.assertEqual(state.row["packet"], old_packet); self.assertEqual(state.row["message_ids"], ["m2"])
        self.assertEqual(state.leases, [("OWNER", "LEASE")]); self.assertEqual(state.checkpoint_calls, 1)
        retained = copy.deepcopy(state.row["assessment"])
        changed = self.source("m3", "b" * 64); changed["messages"][0]["from"] = "New source not assessed"
        with patch.dict(sys.modules, modules): ns["finish_page"]("OWNER", "LEASE", self.page([changed]))
        self.assertEqual(state.row["status"], "pending"); self.assertEqual(state.row["assessment"], retained)
        self.assertEqual(state.row["packet"], old_packet)

    def test_fingerprint_mismatch_rolls_back_prior_header_refresh_and_checkpoint(self):
        ns, state, _, modules = self.fixture(); before = copy.deepcopy(state.__dict__)
        invalid = self.source("m3", "c" * 64)
        with patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(GmailError, "gmail_source_fingerprint_changed"):
                ns["finish_page"]("OWNER", "LEASE", self.page([self.source(), invalid]))
        self.assertEqual(state.__dict__, before)


class ProjectionTransitionTests(unittest.TestCase):
    def fixture(self):
        page_tests = PagePresentationTests()
        ns, state, cursor, modules = page_tests.fixture()
        page_tx = ns["transaction"]
        state.work_status = "waiting_owner"
        state.work_id = stable_id("AWI", stable_id("MSG", "gmail", "OWNER", MAILBOX, "T"))
        state.work_run = "RUN-OLD"
        state.next_action = "Original suggestion"
        original_execute = cursor.execute
        def execute(sql, params):
            if "select %s,%s,thread_id from unnest" in sql:
                state.row["status"] = "pending"
            elif "values (%s,%s,%s,'held',%s)" in sql:
                state.row["status"] = "held"; state.row["hold_reason"] = params[3]
            elif "select status,source_sha256,work_item_id" in sql:
                state.fetch = (state.row["status"], state.row["source_sha256"], state.work_id)
            elif "select thread_id from public.charlie_conversation_threads" in sql:
                state.fetch = ("CONVERSATION",)
            elif "returning execution_id" in sql:
                state.fetch = ("TOOL-NEW",)
            elif "insert into public.charlie_conversation_messages" in sql:
                state.fetch=None
            elif "insert into public.charlie_owner_intents" in sql:
                pass
            elif "update public.charlie_email_sources set latest_message_id" in sql:
                state.row["status"] = "assessed"
                state.row["source_sha256"] = params[2]
                state.row["assessment"] = json.loads(params[4])
                self.assertEqual(params[5], state.work_id)
                state.row["hold_reason"] = ""
            elif "insert into public.charlie_notification_outbox" in sql:
                raise AssertionError("nonurgent reassessment must not replay a notification")
            else:
                original_execute(sql, params)
        cursor.execute = execute
        cursor.fetchone = lambda: state.fetch
        agent = types.ModuleType("modules.agents.charlie_admin")
        agent.validate_assessment = lambda assessment, snapshot: assessment
        admin = types.ModuleType("modules.charlie.admin_work")
        def retain(c, binding, source_message, lease, snapshot, packet):
            state.work_status = "waiting_owner"; state.work_run = "RUN-NEW"
            state.next_action = packet["assessment"]["next_action"]
        admin.retain_email_assessment = retain
        admin.email_assessment_baseline=lambda *a,**k:None
        admin._email_ids=lambda ids:sorted(ids)
        admin.project_email_owner_feedback=lambda *a,**k:{}
        modules.update({"modules.agents": types.ModuleType("modules.agents"),
                        "modules.agents.charlie_admin": agent, "modules.charlie.admin_work": admin})
        def brief():
            row = (state.work_id, "Original model title", state.work_status, state.next_action, "T", None,
                   state.row["source_sha256"], copy.deepcopy(state.row["assessment"]), NOW, state.work_run)
            read_cursor = Cursor([row]); read_cursor.source_statuses = [state.row["status"]]
            # Global pending/held source counts include sources with no retained work.
            read_cursor.counts = [("pending", 999), ("held", 888)]
            ns["transaction"] = transaction(read_cursor)
            try: result = ns["email_brief"]("OWNER")
            finally: ns["transaction"] = page_tx
            self.assertEqual(len(read_cursor.calls), 5)
            return result
        return page_tests, ns, state, modules, brief

    def test_changed_held_and_deferred_sources_hide_stale_cards_until_actual_assessment_save(self):
        for transition in ("changed_sha", "held", "deferred"):
            with self.subTest(transition=transition):
                page_tests, ns, state, modules, brief = self.fixture()
                before = brief(); self.assertEqual(len(before["email_items"]), 1)
                old_packet = copy.deepcopy(state.row["packet"])
                changed = page_tests.source("m3", "b" * 64)
                if transition == "changed_sha":
                    page = page_tests.page([changed])
                elif transition == "held":
                    page = page_tests.page([]); page["held"] = [{"thread_id": "T", "reason": "source held"}]
                else:
                    page = page_tests.page([]); page["deferred"] = ["T"]
                with patch.dict(sys.modules, modules): ns["finish_page"]("OWNER", "LEASE", page)
                pending = brief()
                self.assertEqual(pending["open_total"], 1)
                self.assertEqual(pending["assessed_open_total"], 0)
                self.assertEqual(pending["unassessed_open_total"], 1)
                self.assertEqual(pending["items"], []); self.assertEqual(pending["email_items"], [])
                self.assertIsNone(pending["reply_markup"])
                self.assertNotIn("Original model summary", pending["summary"])
                self.assertIn("1 retained email item awaits an updated assessment.", pending["summary"])
                self.assertEqual(state.row["packet"], old_packet)
                # The actual selected save function restores assessed eligibility.
                if transition != "changed_sha":
                    changed = page_tests.source()
                assessment = {"disposition": "action_needed", "title": "Refreshed title", "summary": "Fresh assessed summary",
                    "next_action": "Fresh next step", "urgent": False, "due_at": None,
                    "evidence_message_ids": [changed["latest_message_id"]], "confidence": .99}
                packet = {"success": True, "agent": {"agent_id": "charlie-admin", "evidence_sufficient": True},
                    "sources": [{"mailbox": MAILBOX, "thread_id": "T", "sha256": changed["source_sha256"]}],
                    "assessment": assessment}
                with patch.dict(sys.modules, modules): ns["save_assessment"]("OWNER", "LEASE", changed, packet)
                restored = brief()
                self.assertEqual(restored["open_total"], 1); self.assertEqual(restored["assessed_open_total"], 1)
                self.assertEqual(restored["unassessed_open_total"], 0)
                self.assertIn("Fresh assessed summary", restored["summary"])
                self.assertEqual(restored["items"][0]["work_item_id"], before["items"][0]["work_item_id"])
                self.assertEqual(restored["email_items"][0]["source_sha256"], changed["source_sha256"])
                self.assertEqual(state.row["packet"], old_packet)

    def test_same_sha_assessed_header_refresh_keeps_card_and_feedback_visible(self):
        page_tests, ns, state, modules, brief = self.fixture()
        before = brief()
        with patch.dict(sys.modules, modules): ns["finish_page"]("OWNER", "LEASE", page_tests.page([page_tests.source()]))
        after = brief()
        self.assertEqual((after["open_total"], after["assessed_open_total"], after["unassessed_open_total"]), (1, 1, 0))
        self.assertEqual(after["email_items"], before["email_items"])
        self.assertIn("From: Actual Sender\nSubject: Actual Subject", after["summary"])
        self.assertIn("Original model summary", after["summary"])
        self.assertEqual(state.row["status"], "assessed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
