# CHARLIE: simplified operating plan

Status: revised proposal, pending owner alignment; no production changes made

## What CHARLIE is for

CHARLIE is Charl's digital chief executive and accountable coordinator. Charl
should be able to send a request once, then CHARLIE should organize the work,
delegate specialist steps, keep the record current, verify the result, carry
out the authorized follow-up and tell Charl only what needs a decision or
meaningful update. CHARLIE is responsible for the complete outcome, not just
for launching an agent.

The worker team should stay small. Add a specialist when there is recurring
work that benefits from its own instructions or tools. Do not create one agent,
cron and handoff file for every category. CORE and Oom Sakkie remain separate
from Charl's personal executive work unless a request explicitly involves them.

## What the Hermes guide taught us

The 4 December 2026 guide documents a substantial Hermes setup: 272 cron
records (including historic and one-off jobs), multiple specialist pipelines,
a case board, manager, dispatcher, separate route and output logs, and several
email, finance, recruitment, travel and file jobs. It also records current
gaps: dispatch did not launch a worker, mail processing covered only partial
batches, SENTINEL failed its local readback, recruitment handoffs were stale,
finance reconciliation was incomplete, and OneDrive operations were degraded
or paused.

The lesson is not that specialists or schedules are wrong. The system had too
many places where work could be considered "running" without reaching a
verified result, and too many separate contracts to keep in sync. The simpler
design keeps one durable work record and one accountable coordinator, and
measures progress by completed outcomes rather than schedules or job counts.

## Simple operating model

1. **One front door:** Telegram is the first CHARLIE interface. A request or
   new source becomes one durable work item, with its exact source and desired
   outcome.
2. **One work ledger:** Each item has a clear status (`received`, `working`,
   `waiting for Charl`, `blocked`, or `done`), owner, next action, due/check-in
   time, assigned worker, evidence and completion check. This is the source of
   truth; transient agent output and schedule records are evidence, not the
   work record.
3. **A small worker team:** CHARLIE assigns a bounded step to the appropriate
   specialist. Workers return their findings, changes made, evidence and
   remaining step in a consistent format. CHARLIE verifies that result before
   updating the ledger or calling the task complete.
4. **One follow-up loop:** A single supervisor checks due work, resumes
   unfinished tasks, retries only safe idempotent steps, and escalates real
   blockers. A concise daily briefing can summarize progress; it is not a
   second queue or source of truth.
5. **Telegram decision cards:** If Charl's choice is required, CHARLIE sends
   the exact decision, options and consequence. His selection resumes the same
   work item. Routine, reversible actions can proceed under clear standing
   rules. Financial commitments, external messages with material consequences,
   applications, purchases, publication, deletion/sharing and permission
   expansion need an explicit rule or specific approval.

Every run should distinguish: scheduled, ran, output read, worker result
verified, target read back, and owner notification delivered. "Scheduled" or
"ran" must never be reported as "done." Bounded batches must expose what remains
unprocessed and continue from a saved cursor.

## First useful release

The original source slice adds a private work ledger with Telegram actions to
capture, list and complete items. Keep that as the durable-state foundation,
but it is not by itself the working digital CEO Charl asked for. The first
useful release should include one real delegated task from intake through
verified closure:

- Charl sends a bounded request in Telegram.
- CHARLIE records it once and assigns one available specialist.
- The specialist returns evidence and a proposed next step.
- CHARLIE checks the result against the requested outcome, updates the same
  work item, and either completes it, continues safe work, or asks Charl one
  specific decision.
- Charl can later ask for status or answer the decision in the same Telegram
  thread; CHARLIE resumes the existing item instead of starting over.

Start with internal research or another task whose sources and tools are
already available. Do not claim live email management until each account and
its actual permissions are verified. Add one email workflow later: detect a
message, track it, prepare a reply or follow-up, then verify the resulting
draft/task/calendar record. Add send authority only through clear standing
rules or the owner's approval.

## System boundary

The target system is CHARLIE on Render, using its existing separate CHARLIE
Telegram bot and the application repository's Supabase ledger. This is the
system to build, deploy and make operational as Charl's CEO.

The attached guide describes a separate Hermes `charlie` profile under
`/opt/data/profiles/charlie/`. Hermes was an intermediate attempt and is useful
only as a source of lessons about desired behavior and failure modes. Do not
connect its Telegram bot, runtime, schedules, account credentials, records or
queues to Render CHARLIE. Do not migrate or disconnect Hermes as part of this
release. Keep the two systems separate so their jobs, messages and state
cannot be confused.

The Render bot is already separate, so no new bot or front door is needed. The
release work belongs in the existing Render application path. Confirm the
Render service, bot configuration and database deployment target before
release; verify that messages go only to the Render bot and that Hermes
remains untouched.

## Current Render code findings

The application already has a private Telegram executive handler and an
owner-bound Supabase conversation store. The private executive and CORE Build
Relay use distinct environment settings and credentials. They share a webhook
route in the application, but this does not connect either one to Hermes.

The prepared source change adds only work-item capture, listing and owner
closure. It does not execute or delegate a general work request. The currently
registered agent runtime inspected for this release contains farm/operations
and ledger specialists; I did not find a general personal-admin or research
worker, nor a Microsoft 365 mail/calendar worker. The existing private
executive can use its registered capabilities, but it cannot complete a
personal-admin task for which no connected worker or service exists.

That makes the ledger a useful foundation, not a complete CEO release. Before
calling Release 1 operational, add and connect one relevant worker and prove
its task can be resumed, verified and closed through the same Render bot. The
first worker's scope should match an actually available source/tool; email
automation waits until the mailbox connection and permissions are confirmed.

## Staged build

1. **Confirm the Render baseline.** Identify the existing Render service,
   Telegram bot configuration, database and available worker path. Keep
   Hermes entirely outside this release. Compare actual account permissions
   to configured scopes before claiming a provider is connected.
2. **Make the work ledger authoritative.** Capture and retrieve commitments
   across conversations, with source identity, status, next action and
   idempotent updates.
3. **Prove one specialist loop.** Delegate one real internal task, verify its
   result, update the ledger and report back through the same interface.
4. **Connect one mailbox read-only.** Reconcile all pages, exact message IDs,
   unread/held/processed counts, and a Telegram attention path. Then add
   drafts and related follow-ups. Expand to other mailboxes only after this
   works reliably.
5. **Add calendar, contacts, files and recurring work** one service at a time,
   using native authorization, a clear scope and readback for changes.
6. **Grow the agent team only when measured work needs it.** Add finance,
   recruitment, project, travel or social specialists after their inputs,
   authority, output format and verification are clear.

## Release gates

Before any live release, confirm the Render service, branch integration,
database migration and bot configuration. A live acceptance walkthrough then
needs to show a request sent to the Render Telegram bot, one delegated worker,
the worker's actual output, a verified ledger update, status retrieval in a
later conversation, and a decision card that resumes the same work item.
Account-facing work must also show provider readback. Verify the Hermes bot
and records were not touched. Do not call CHARLIE fully operational until that
walkthrough passes.

