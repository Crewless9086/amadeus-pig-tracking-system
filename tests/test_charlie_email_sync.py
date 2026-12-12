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
