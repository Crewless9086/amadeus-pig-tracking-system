"""Resumable Gmail coverage and bounded, source-linked thread extraction."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

from modules.charlie.gmail_client import MAILBOX, GmailError


def new_checkpoint(profile, *, now=None):
    now = now or datetime.now(timezone.utc)
    cutoff = int((now - timedelta(days=30)).timestamp())
    return {"version": 1, "phase": "initial", "query_index": 0, "page_token": None,
            "queries": [f"in:inbox after:{cutoff-1}", f"in:sent after:{cutoff-1}",
                        f"in:inbox is:unread before:{cutoff}"],
            "history_id": str(profile["historyId"]), "initial_started_at": now.isoformat(),
            "pages": 0, "observed_message_ids": 0, "last_completed_at": None}


def live_history_during_backfill(client, checkpoint):
    """New replies must not wait behind an initial historical mailbox backlog."""
    if checkpoint.get("phase") != "initial":
        raise GmailError("gmail_initial_checkpoint_required")
    live = {"version": 1, "phase": "history", "history_id": checkpoint["history_id"],
        "page_token": checkpoint.get("live_page_token"), "pages": 0,
        "observed_message_ids": 0, "last_completed_at": None}
    page = read_page(client, live)
    page["checkpoint"] = {**checkpoint, "history_id": page["checkpoint"]["history_id"],
        "live_page_token": page["checkpoint"].get("page_token"),
        "last_live_completed_at": page["checkpoint"].get("last_completed_at")}
    page["coverage"].update(scope_complete=False, phase="initial", remaining="initial_backfill_and_live_history")
    return page


def read_page(client, checkpoint, *, already_unavailable=()):
    """Advance ONLY after caller atomically retains every result and the next checkpoint.

    A thread GET returning 404 leaves that thread unavailable, never deleted.
    Other fetch errors still block the page unless explicitly held for size or
    encoding. Stable source/work identities make repeated pages harmless.
    """
    state = json.loads(json.dumps(checkpoint))
    if state.get("version") != 1 or state.get("phase") not in {"initial", "history"}:
        raise GmailError("gmail_checkpoint_invalid")
    initial = state["phase"] == "initial"
    # Only a completed live page committed just before this initial scan can
    # supply these IDs. Never carry the exclusion into the checkpoint.
    if type(already_unavailable) not in (tuple, frozenset) or len(already_unavailable) > 5:
        raise GmailError("gmail_checkpoint_invalid")
    if already_unavailable:
        from modules.charlie.gmail_client import _ID
        if (not initial or state.get("live_page_token") or not state.get("last_live_completed_at")
                or any(type(tid) is not str or not _ID.fullmatch(tid) for tid in already_unavailable)):
            raise GmailError("gmail_checkpoint_invalid")
        already_unavailable = frozenset(already_unavailable)
    if initial:
        index = state["query_index"]
        page = client.initial_page(state["queries"][index], state.get("page_token"))
        entries = page.get("messages", [])
    else:
        page = client.history_page(state["history_id"], state.get("page_token"))
        entries = []
        for event in page.get("history", []):
            if not isinstance(event, dict):
                raise GmailError("gmail_history_page_invalid")
            # Deletion-only changes do not masquerade as fresh inbound messages.
            for kind in ("messagesAdded", "labelsAdded", "labelsRemoved"):
                entries.extend(row.get("message") for row in event.get(kind, []))
    if (not isinstance(entries, list) or any(not isinstance(m, dict) or not m.get("id") for m in entries)
            or not isinstance(page.get("nextPageToken", ""), str)):
        raise GmailError("gmail_page_invalid")
    threads, held, deferred, seen = {}, [], [], set()
    for message in entries:
        thread_id = message.get("threadId") or client.message_thread_id(message["id"])
        if thread_id not in seen:
            seen.add(thread_id)
            if thread_id in already_unavailable:
                continue  # Already held in the live page, even beyond this page's fetch limit.
            if len(threads) + len(held) >= 5:
                deferred.append(thread_id)
                continue
            try:
                try:
                    raw = client.thread(thread_id)
                except GmailError as exc:
                    if (exc.code in {"google_http_error", "google_response_failed"}
                            and type(exc.status) is int and exc.status == 404):
                        held.append({"thread_id": thread_id, "reason": "gmail_thread_unavailable"})
                        continue
                    raise
                threads[thread_id] = extract_thread(raw)
            except GmailError as exc:
                if exc.code not in {"gmail_large_thread_held", "gmail_large_or_empty_thread_held",
                                    "gmail_message_encoding_held", "google_response_too_large"}:
                    raise
                held.append({"thread_id": thread_id, "reason": exc.code})
    next_token = page.get("nextPageToken") or None
    state["page_token"] = next_token
    state["pages"] += 1
    state["observed_message_ids"] += len({m["id"] for m in entries})
    # Counters describe observations, not a fabricated unique mailbox total.
    state["last_page_at"] = datetime.now(timezone.utc).isoformat()
    if not next_token:
        if initial and index + 1 < len(state["queries"]):
            state["query_index"] += 1
        else:
            state["phase"] = "history"
            if not initial:
                history_id = str(page.get("historyId") or "")
                if not history_id.isdigit():
                    raise GmailError("gmail_history_page_invalid")
                state["history_id"] = history_id
            state["last_completed_at"] = state["last_page_at"]
    return {"threads": list(threads.values()), "held": held, "deferred": deferred, "checkpoint": state,
            "coverage": {"phase": state["phase"], "page_complete": True,
                "scope_complete": (state["last_completed_at"] is not None and not state["page_token"]
                                   and not held and not deferred and not already_unavailable),
                "held_threads_this_page": len(held),
                "remaining": "more_pages" if next_token else
                    "more_initial_queries" if state["phase"] == "initial" else "caught_up_to_history_checkpoint",
                "unique_total": None, "page_message_observations": len({m["id"] for m in entries})}}


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, _attrs):
        if tag in {"script", "style"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _body(part):
    plain, html, attachments = [], [], []
    def walk(node):
        if node.get("filename") or (node.get("body") or {}).get("attachmentId"):
            attachments.append({"filename": str(node.get("filename") or ""),
                "mime_type": str(node.get("mimeType") or ""),
                "size": (node.get("body") or {}).get("size")})
            return
        data = (node.get("body") or {}).get("data")
        if data and node.get("mimeType") in {"text/plain", "text/html"}:
            try:
                value = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True).decode("utf-8")
            except (ValueError, UnicodeError):
                raise GmailError("gmail_message_encoding_held") from None
            (plain if node["mimeType"] == "text/plain" else html).append(value)
        for child in node.get("parts", []):
            walk(child)
    walk(part)
    if plain:
        return "\n".join(plain), attachments
    parser = _Text()
    parser.feed("\n".join(html))
    return "\n".join(parser.parts), attachments


def extract_thread(thread):
    messages = []
    for item in thread["messages"]:
        payload = item.get("payload") or {}
        headers = {str(h.get("name") or "").casefold(): str(h.get("value") or "")
                   for h in payload.get("headers", [])}
        body, attachments = _body(payload)
        if len(body) > 24_000:
            raise GmailError("gmail_large_thread_held")
        messages.append({"message_id": item["id"], "thread_id": thread["id"],
            "internal_date": int(item["internalDate"]), "labels": sorted(item.get("labelIds", [])),
            "from": headers.get("from", ""), "to": headers.get("to", ""),
            "subject": headers.get("subject", ""), "body": body, "attachments": attachments,
            "outbound": "SENT" in item.get("labelIds", [])})
    messages.sort(key=lambda m: (m["internal_date"], m["message_id"]))
    if not messages or sum(len(m["body"]) for m in messages) > 60_000:
        raise GmailError("gmail_large_or_empty_thread_held")
    return {"mailbox": MAILBOX, "thread_id": thread["id"], "messages": messages,
            "source_sha256": message_fingerprint(messages),
            "latest_message_id": messages[-1]["message_id"],
            "gmail_url": "https://mail.google.com/mail/u/" + MAILBOX + "/#all/" + thread["id"],
            "observed_at": datetime.now(timezone.utc).isoformat()}


def message_fingerprint(messages):
    canonical = json.dumps(messages, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
