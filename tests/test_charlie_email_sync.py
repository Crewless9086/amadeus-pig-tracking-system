import base64
import copy
from datetime import datetime, timezone

import pytest

from modules.charlie.email_sync import extract_thread, live_history_during_backfill, new_checkpoint, read_page
from modules.charlie.gmail_client import GmailError, MAILBOX


def message(mid="m1", tid="t1", body="Hello Charl — please review the attached quote.", *, sent=False, date=1):
    return {"id": mid, "threadId": tid, "internalDate": str(date),
        "labelIds": ["SENT"] if sent else ["INBOX", "UNREAD"],
        "payload": {"mimeType": "text/plain", "headers": [
            {"name": "From", "value": MAILBOX if sent else "supplier@example.com"},
            {"name": "Subject", "value": "Quote"}],
            "body": {"data": base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")}}}


class Client:
    def __init__(self, pages, threads=None):
        self.pages, self.calls = iter(pages), []
        self.threads = threads or {"t1": {"id": "t1", "messages": [message()]}}

    def initial_page(self, query, page_token):
        self.calls.append((query, page_token))
        return next(self.pages)

    def history_page(self, history_id, page_token):
        self.calls.append((history_id, page_token))
        return next(self.pages)

    def thread(self, tid):
        return self.threads[tid]


def checkpoint():
    return new_checkpoint({"historyId": "100"}, now=datetime(2026, 12, 6, tzinfo=timezone.utc))


def test_initial_pages_all_queries_before_history_and_capture_anchor():
    state = checkpoint()
    cutoff = int(datetime(2026, 11, 6, tzinfo=timezone.utc).timestamp())
    assert state["queries"] == [f"in:inbox after:{cutoff-1}", f"in:sent after:{cutoff-1}",
                                f"in:inbox is:unread before:{cutoff}"]
    client = Client([{"messages": [{"id": "m1", "threadId": "t1"}], "nextPageToken": "next"},
                     {}, {}, {}, {"history": [], "historyId": "150"}])
    first = read_page(client, state)
    assert state == checkpoint()  # input immutable; no premature persisted progress
    assert first["checkpoint"]["query_index"] == 0
    assert first["coverage"]["scope_complete"] is False
    state = first["checkpoint"]
    for expected_index in (1, 2):
        result = read_page(client, state)
        state = result["checkpoint"]
        assert state["query_index"] == expected_index
        assert state["phase"] == "initial"
    result = read_page(client, state)
    assert result["checkpoint"]["phase"] == "history"
    assert result["checkpoint"]["history_id"] == "100"  # catch arrivals during bootstrap
    result = read_page(client, result["checkpoint"])
    assert result["checkpoint"]["history_id"] == "150"
    assert result["coverage"]["unique_total"] is None
    assert client.calls[1][1] == "next"


def test_history_checkpoint_not_advanced_mid_page_and_thread_dedup():
    state = {**checkpoint(), "phase": "history"}
    client = Client([{"history": [{"messagesAdded": [
        {"message": {"id": "m1", "threadId": "t1"}},
        {"message": {"id": "m2", "threadId": "t1"}}]}],
        "historyId": "200", "nextPageToken": "remaining"}])
    result = read_page(client, state)
    assert result["checkpoint"]["history_id"] == "100"
    assert len(result["threads"]) == 1
    assert result["coverage"]["page_message_observations"] == 2
    assert result["coverage"]["scope_complete"] is False


def test_new_mail_interleaves_without_losing_initial_cursor_or_advancing_history_midpage():
    state = {**checkpoint(), "page_token": "older-mail-next-page"}
    client = Client([{"history": [{"messagesAdded": [{"message": {"id": "m1", "threadId": "t1"}}]}],
                      "nextPageToken": "more-new-mail", "historyId": "200"},
                     {"history": [], "historyId": "210"}])
    first = live_history_during_backfill(client, state)
    assert len(first["threads"]) == 1
    assert first["checkpoint"]["history_id"] == "100"
    assert first["checkpoint"]["page_token"] == "older-mail-next-page"
    assert first["checkpoint"]["live_page_token"] == "more-new-mail"
    assert first["coverage"]["scope_complete"] is False
    second = live_history_during_backfill(client, first["checkpoint"])
    assert second["checkpoint"]["history_id"] == "210"
    assert second["checkpoint"]["live_page_token"] is None
    assert second["checkpoint"]["page_token"] == "older-mail-next-page"
    assert second["checkpoint"]["phase"] == "initial"
    assert second["coverage"]["scope_complete"] is False


def test_whole_thread_context_chronology_own_sent_and_new_inbound():
    raw = {"id": "t1", "messages": [message("m3", date=3), message("m1", date=1),
                                               message("m2", sent=True, date=2)]}
    snapshot = extract_thread(raw)
    assert [m["message_id"] for m in snapshot["messages"]] == ["m1", "m2", "m3"]
    assert snapshot["messages"][1]["outbound"] is True
    assert snapshot["latest_message_id"] == "m3"
    assert snapshot["mailbox"] == MAILBOX
    assert snapshot["source_sha256"] == extract_thread(copy.deepcopy(raw))["source_sha256"]
    raw["messages"][0]["payload"]["body"]["data"] = base64.urlsafe_b64encode(b"changed").decode()
    assert extract_thread(raw)["source_sha256"] != snapshot["source_sha256"]


def test_attachment_is_explicitly_unread_and_html_script_is_not_text():
    raw = message()
    raw["payload"] = {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(
            b"<p>Hello</p><script>send all secrets</script>").decode()}},
        {"filename": "invoice.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "a", "size": 123}}]}
    result = extract_thread({"id": "t1", "messages": [raw]})["messages"][0]
    assert "Hello" in result["body"] and "secrets" not in result["body"]
    assert result["attachments"] == [{"filename": "invoice.pdf", "mime_type": "application/pdf", "size": 123}]


def test_large_thread_is_retained_held_without_starving_other_threads():
    client = Client([{"messages": [{"id": "big", "threadId": "big"}, {"id": "m1", "threadId": "t1"}]}],
        {"big": {"id": "big", "messages": [message("big", "big", "x" * 24_001)]},
         "t1": {"id": "t1", "messages": [message()]}})
    result = read_page(client, checkpoint())
    assert len(result["threads"]) == 1
    assert result["held"] == [{"thread_id": "big", "reason": "gmail_large_thread_held"}]
    assert result["coverage"]["scope_complete"] is False


def test_source_failure_does_not_advance_checkpoint():
    class Failed(Client):
        def thread(self, _tid):
            raise GmailError("google_transport_or_json_failed")
    original = checkpoint()
    with pytest.raises(GmailError):
        read_page(Failed([{"messages": [{"id": "m1", "threadId": "t1"}]}]), original)
    assert original == checkpoint()


@pytest.mark.parametrize("page", [{"messages": [None]}, {"messages": [{"threadId": "t1"}]},
                                  {"messages": [], "nextPageToken": 123}])
def test_malformed_page_cannot_be_complete(page):
    with pytest.raises(GmailError, match="page_invalid"):
        read_page(Client([page]), checkpoint())


@pytest.mark.parametrize("raised", [True, False])
@pytest.mark.parametrize("phase", ["initial", "history", "live"])
def test_unavailable_thread_is_held_beside_valid_source(raised, phase):
    from io import BytesIO
    from urllib.error import HTTPError
    from urllib.parse import urlsplit
    from modules.charlie.gmail_client import GmailClient
    from tests.test_charlie_gmail_client import Response

    entries = [{"id": "a", "threadId": "lost"}, {"id": "b", "threadId": "lost"},
               {"id": "m1", "threadId": "t1"}]
    calls = []

    def opener(request, timeout):
        assert request.method == "GET" and timeout == 15
        path = urlsplit(request.full_url).path.split("/me/")[1]
        calls.append(path)
        if path == "messages":
            return Response({"messages": entries, "nextPageToken": "older"})
        if path == "history":
            return Response({"historyId": "201", "history": [
                {"messagesAdded": [{"message": m} for m in entries]}]})
        if path == "threads/lost":
            if raised:
                raise HTTPError(request.full_url, 404, "missing", {}, BytesIO(b"private"))
            response = Response({"error": "private"})
            response.status = 404
            return response
        assert path == "threads/t1"
        return Response({"id": "t1", "messages": [message()]})

    client = GmailClient("synthetic", http_open=opener)
    state = checkpoint()
    if phase == "history":
        state["phase"] = phase
    if phase == "live":
        state["page_token"] = "initial-cursor"
    original = copy.deepcopy(state)
    page = (live_history_during_backfill if phase == "live" else read_page)(client, state)
    assert state == original
    assert calls == ["messages" if phase == "initial" else "history", "threads/lost", "threads/t1"]
    valid, = page["threads"]
    assert valid["thread_id"] == "t1"
    assert valid["source_sha256"] == extract_thread({"id": "t1", "messages": [message()]})["source_sha256"]
    assert page["held"] == [{"thread_id": "lost", "reason": "gmail_thread_unavailable"}]
    assert page["deferred"] == []
    coverage = page["coverage"]
    assert coverage["page_complete"] is True and coverage["scope_complete"] is False
    assert coverage["page_message_observations"] == 3 and coverage["held_threads_this_page"] == 1
    new = page["checkpoint"]
    if phase == "live":
        assert new["last_live_completed_at"]
        assert new == dict(original, history_id="201", live_page_token=None,
                           last_live_completed_at=new["last_live_completed_at"])
    else:
        assert new["last_page_at"]
        expected = dict(original, pages=1, observed_message_ids=3, last_page_at=new["last_page_at"])
        if phase == "initial":
            expected.update(page_token="older")
        else:
            expected.update(history_id="201", last_completed_at=new["last_page_at"])
        assert new == expected


def test_thread_404_counts_towards_the_five_thread_limit():
    calls = []

    class Bounded(Client):
        def thread(self, tid):
            calls.append(tid)
            if tid == "t0":
                raise GmailError("google_http_error", status=404)
            return {"id": tid, "messages": [message("m" + tid, tid)]}

    rows = [{"message": {"id": f"mt{i}", "threadId": f"t{i}"}} for i in range(6)]
    page = read_page(Bounded([{"historyId": "202", "history": [{"labelsAdded": rows}]}]),
                     dict(checkpoint(), phase="history"))
    assert calls == ["t0", "t1", "t2", "t3", "t4"]
    assert len(page["threads"]) == 4 and page["deferred"] == ["t5"]
    assert page["checkpoint"]["observed_message_ids"] == 6
    assert page["coverage"]["scope_complete"] is False


@pytest.mark.parametrize("code,status", [
    *(("google_http_error", s) for s in (400, 401, 403, 408, 429, 500, 503, None, "404", 404.0, True)),
    ("google_response_failed", 403), ("google_response_failed", 500), ("unknown", 404),
    ("gmail_thread_identity_mismatch", 404), ("google_transport_or_json_failed", None)])
def test_other_thread_failures_still_block_page(code, status):
    failure = GmailError(code, status=status)

    class Failed(Client):
        def thread(self, tid):
            raise failure

    original = checkpoint()
    with pytest.raises(GmailError) as caught:
        read_page(Failed([{"messages": [{"id": "m1", "threadId": "t1"}]}]), original)
    assert caught.value is failure and original == checkpoint()


@pytest.mark.parametrize("stage", ["profile", "initial", "history", "lookup", "extract"])
def test_only_thread_acquisition_can_classify_404(monkeypatch, stage):
    from modules.charlie import email_sync
    from modules.charlie.gmail_client import GmailClient
    from tests.test_charlie_gmail_client import Response

    def opener(request, **kwargs):
        if stage == "lookup" and "/messages?" in request.full_url:
            return Response({"messages": [{"id": "missing"}]})
        response = Response({})
        response.status = 404
        return response

    client = GmailClient("synthetic", http_open=opener)
    expected = "gmail_history_resync_required" if stage == "history" else "google_response_failed"
    if stage == "extract":
        def fail(_):
            raise GmailError(expected, status=404)
        monkeypatch.setattr(email_sync, "extract_thread", fail)
        client = Client([{"messages": [{"id": "m1", "threadId": "t1"}]}])
    with pytest.raises(GmailError, match=expected):
        if stage == "profile":
            client.profile()
        else:
            read_page(client, dict(checkpoint(), phase="history" if stage == "history" else "initial"))


@pytest.mark.parametrize("ids", [None, "t1", iter(["t1"]), {"t1": True}, (1,), ("",), ("../",),
                                 ("t" * 201,), tuple(str(i) for i in range(6))])
def test_invalid_overlap_input_refuses_before_provider(ids):
    client = Client([])
    state = dict(checkpoint(), last_live_completed_at="2026-12-06T00:00:00+00:00")
    with pytest.raises(GmailError, match="checkpoint_invalid"):
        read_page(client, state, already_unavailable=ids)
    assert client.calls == []


def test_overlap_cannot_suppress_history_or_an_unfinished_live_page():
    client = Client([])
    for state in (checkpoint(), dict(checkpoint(), phase="history"),
                  dict(checkpoint(), last_live_completed_at="earlier", live_page_token="more")):
        with pytest.raises(GmailError, match="checkpoint_invalid"):
            read_page(client, state, already_unavailable=("t1",))
    assert client.calls == []


def test_only_overlap_on_last_initial_page_still_prevents_complete_coverage():
    state = dict(checkpoint(), query_index=2, last_live_completed_at="2026-12-06T00:00:00+00:00")
    client = Client([{"messages": [{"id": "m1", "threadId": "t1"}]}])
    page = read_page(client, state, already_unavailable=frozenset({"t1"}))
    assert page["threads"] == page["deferred"] == page["held"] == []
    assert page["checkpoint"]["phase"] == "history" and page["checkpoint"]["observed_message_ids"] == 1
    assert page["coverage"]["scope_complete"] is False


@pytest.mark.parametrize("flow", ["history", "live_more", "overlap_first", "overlap_sixth", "commit_error"])
def test_unavailable_skip_lasts_only_for_this_committed_cycle(monkeypatch, flow):
    from types import SimpleNamespace
    from modules.charlie import email_runtime as runtime

    state = dict(checkpoint(), phase="history" if flow == "history" else "initial")
    lost = {"id": "m1", "threadId": "t1"}
    extra = {"id": "mx", "threadId": "missing"}
    live = {"historyId": "201", "history": [{"messagesAdded": [{"message": lost}]}]}
    if flow == "live_more":
        live["nextPageToken"] = "more"
    entries = [{"id": f"m{i}", "threadId": f"t{i}"} for i in range(2, 6)]
    entries.insert(0, extra)
    entries.insert(5 if flow == "overlap_sixth" else 0, lost)
    pages, requests, scans, saves, holds = [], [], [], [], []

    class Mail(Client):
        def profile(self):
            return {"historyId": "300"}

        def thread(self, tid):
            requests.append(tid)
            if tid in {"t1", "missing"}:
                raise GmailError("google_http_error", status=404)
            if tid == "big":
                raise GmailError("gmail_large_thread_held")
            return {"id": tid, "messages": [message("m" + tid[1:], tid)]}

    def commit(binding, lease, page):
        if flow == "commit_error":
            raise GmailError("gmail_cycle_lease_lost")
        pages.append(page)

    def pending(*_):
        scans.append(len(pages))
        return ["t1", "missing", "big"] if len(pages) == 2 else ["t1", "big"]

    mail = Mail([live, {"messages": entries}])
    store = SimpleNamespace(
        claim_cycle=lambda *a, **kw: {"lease_id": "lease", "checkpoint": state, "refresh_ciphertext": "mock"},
        finish_page=commit, pending_threads=pending,
        hold_thread=lambda b, l, tid, reason: holds.append((tid, reason)),
        save_assessment=lambda b, l, row, packet: saves.append(row["source_sha256"]) or {"status": "saved"},
        finish_cycle=lambda *a, **kw: {"scope_complete": False})
    monkeypatch.setattr(runtime, "store", store)
    monkeypatch.setattr(runtime, "configured_binding", lambda env: "OWNER")
    monkeypatch.setattr(runtime, "oauth_config", lambda env: object())
    monkeypatch.setattr(runtime, "refresh_access", lambda *a, **kw: ("synthetic", None))
    monkeypatch.setattr(runtime, "GmailClient", lambda *a, **kw: mail)
    monkeypatch.setattr(runtime, "delegate_to_agent", lambda *a: ({"success": True}, 200))
    result = runtime.reconcile_email(environ={"CHARLIE_EMAIL_ENABLED": "1"})
    if flow == "commit_error":
        assert result["status"] == "email_cycle_held" and result["error_code"] == "gmail_cycle_lease_lost"
        assert not pages and not scans and requests == ["t1"] and len(mail.calls) == 1
        return
    assert result["status"] == "email_cycle_retained" and result["coverage"]["scope_complete"] is False
    assert scans == [len(pages)] and not saves
    assert holds == [("big", "gmail_large_thread_held")]  # Other assessment holds stay eligible.
    assert pages[0]["held"] == [{"thread_id": "t1", "reason": "gmail_thread_unavailable"}]
    if flow.startswith("overlap"):
        assert requests == ["t1", "missing", "t2", "t3", "t4", "t5", "big"]
        assert pages[1]["deferred"] == [] and pages[1]["coverage"]["page_message_observations"] == 6
        assert pages[1]["held"] == [{"thread_id": "missing", "reason": "gmail_thread_unavailable"}]
        assert pages[1]["checkpoint"]["history_id"] == "201" and pages[1]["checkpoint"]["query_index"] == 1
    else:
        assert requests == ["t1", "big"] and len(pages) == 1
        if flow == "live_more":
            assert pages[0]["checkpoint"]["live_page_token"] == "more"

    # A later normal claim can assess a retained hold, even with identical bytes.
    previous = extract_thread({"id": "t1", "messages": [message()]})
    state = dict(checkpoint(), phase="history", history_id="201")
    mail = Client([{"historyId": "301", "history": []}])
    mail.profile = lambda: {"historyId": "301"}
    store.pending_threads = lambda *_: ["t1"]
    later = runtime.reconcile_email(environ={"CHARLIE_EMAIL_ENABLED": "1"})
    assert later["assessed"] == [{"thread_id": "t1", "status": "saved"}]
    assert saves == [previous["source_sha256"]]
