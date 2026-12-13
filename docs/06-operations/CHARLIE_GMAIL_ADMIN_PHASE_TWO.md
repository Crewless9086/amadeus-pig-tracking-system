# CHARLIE Gmail Admin â€” Phase Two

Lifecycle: active technical implementation/release reference; not permission to
apply a migration, publish Google configuration or claim live acceptance.

## Owner outcome

Keep it simple and reduce Charl's workload/family interruptions. One native
Admin specialist reads `charlnieuwendyk@gmail.com`, retains useful obligations
and waiting replies in the existing work ledger and reports through
`@PrivateCharlieBot`. Avoid n8n and expand only after a real live outcome.

Charl approved the saved Phase Two plan and instructed implementation. The
attached Hermes document is historical design evidence, not runtime authority.
Existing Hermes, n8n, other mailboxes, farm settings and the suspended legacy
runner remain unchanged.

## Existing systems reused

The existing owner session/bot binding, `charlie_admin_work_items`, conversation
source records, immutable tool evidence, registered-agent runtime, shared daily
model budget and notification outbox remain the owning systems. The new email
source table is ingestion/provenance metadata, not another task or case queue.
Gmail remains authoritative for actual email content and mailbox state.

The model receives complete bounded relevant threads as untrusted data. Its
typed findings can recommend internal follow-up; they cannot call mail tools,
grant authority, send, draft, mark read, label, archive, delete, manage filters,
change calendar/contacts or invoke farm/release/payment operations. The Gmail
transport exposes only GET reads plus Google's token exchange/refresh endpoint.
It verifies the actual account each cycle and refuses a broader token grant.

Each source has account/thread/message identities and a complete text/metadata
fingerprint. New replies retain one work item, preserve prior agent evidence and
do not reopen completed/cancelled work. Actual deadlines with timezone can be
retained; date-only or uncertain timing is described without inventing an hour.
Below96% confidence is advisory. Unsupported threads remain held without stopping
unrelated threads.

## Authorization and configuration

Read-only Google Console observation still shows project `charlie-513620`,
External/Testing, one existing Desktop client and incomplete production Branding.
Existing grant/token custody has not been copied or inferred. A new hosted Web
client in that same project is proposed because the native HTTPS callback must
survive this development session. Preserve the Desktop client and valid grants.

The concrete proposed callback is:

`https://amadeus-pig-tracking-system.onrender.com/api/charlie/private/gmail/callback`

The owner starts at `/api/charlie/private/gmail/connect` with the existing strict
admin session. The browser posts from the same origin, and OAuth uses random
one-use10-minute state bound to that session, client/redirect/encryption identity
and encrypted PKCE verifier. Google returns directly to the callback; no copied
authorization code, token or return URL enters Telegram/chat. Wrong account,
scope, session, state, expiry or replay cannot install a connection.

Proposed hosted keys (names only):

| Key | Purpose |
| --- | --- |
| `CHARLIE_GMAIL_CLIENT_ID` | Actual new Web client identity |
| `CHARLIE_GMAIL_CLIENT_SECRET` | Server-side Google client secret |
| `CHARLIE_GMAIL_REDIRECT_URI` | Exact HTTPS callback above |
| `CHARLIE_GMAIL_ENCRYPTION_KEY` | Generated Fernet key retained in hosted secret custody |
| `CHARLIE_EMAIL_ENABLED` | Explicit native runtime activation; absent/default is off |

The existing LLM model/allowlist and daily budget are reused. No additional AI,
Google or Render subscription or paid plan is proposed. Missing email
configuration must not prevent the farm web service from starting.

Complete the existing project's required branding with the actual hosted public
information/privacy routes, then review production/personal-use publishing.
Publishing/verification are distinct. Gmail restricted-scope personal-use
exceptions must be assessed from actual usage; do not invent a required paid
assessment or bypass a Google security warning. Check that model-provider
voluntary training/data-sharing is disabled for Google data before live analysis;
do not claim zero provider retention or infer account settings from API defaults.

The requested first native grant is `gmail.readonly`. Google's External/Testing
seven-day refresh-token limit is addressed by the appropriate production grant,
not weekly re-keying. Store only encrypted offline refresh material; short-lived
access tokens remain in memory and refresh automatically. A genuine revocation
gets one secure reconnect link. Google consent/MFA cannot be bypassed. Future
Gmail management uses this same client/account connection with a separately
agreed scope; it does not require creating fresh API keys every week.

## Native operation and delivery

One opt-in Render process loop wakes every minute and claims canonical work due
about every10minutes. A10-minute connector lease serializes web workers; stale
attempts cannot overwrite another cycle. A saved checkpoint resumes initial
30-day Inbox/Sent and older-unread catch-up. Epoch boundaries avoid Gmail's PST
date interpretation. Live history is interleaved while backfill remains, so new
mail is not held behind historical catch-up. Expired history starts an honestly
reported bounded resync; prior work is retained.

At most five complete thread fetches per page and three assessments per cycle
keep work bounded. Further source identities are retained pending; large or
unsupported content is held explicitly. Coverage includes pending/held/assessed
counts and cannot be complete merely because one provider page ended.

Only new urgent findings and one08h00SAST brief use the existing outbox. Email
events have one explicit native consumer; the legacy generic consumer leaves
them alone. Current owner/chat binding is checked before sending. A provider
receipt is retained, while timeout or missing confirmation is held without a
blind resend. Telegram short views show how many items remain and link back to
the actual Gmail thread. On-demand status uses the same canonical ledger.

## Database and release boundary

The CLI-generated migration `20261206112436_charlie_gmail_readonly_admin` appends
only Gmail25 after the exact receipted24-entry ROOTLINE prefix
`c7dcc6f6c4db581a9eb54baac0a80e64288d1a58d2a958d25bbf764d2c384285`.
That prefix includes the already-applied Eskom, delivered-report history and
notification-candidate indexes. The SQL identifier
is unchanged because this Gmail migration has never been applied; its governed
ordinal is25. The old Gmail22/23/24 candidates and their evidence remain historical.
It creates two private connector/OAuth-state tables and one public-schema source
link table with RLS and no anon/authenticated/PUBLIC access. The fixed catalogue
contract verifies all new structure/internal FK fields, effective table/column
ACLs including PG17MAINTAIN, scoped grantor/role/default custody and unchanged
parent data/catalogue. A bounded production catalogue observation also identified
six existing private intake/delivery tables with RLS disabled and public-client
privileges: owner bindings, threads, messages, intents, tool executions and the
notification outbox. Before importing email, this same owning migration enables
RLS and removes PUBLIC/anon/authenticated privileges on those exact six tables.
PostgreSQL17 table REVOKE also removes corresponding direct column privileges;
residual inherited/table/column access must still be zero. All nonpublic grants,
grantors, role attributes/membership, defaults and every ordered parent row are
preserved. This is catalogue posture evidence, not proof of REST reachability.
No unrelated table, shared role/default privilege or farm rail is changed.
Prior receipts/checkpoints are not rewritten or rebased.

ROOTLINE owns shared release serialization. Reconcile actual current main,
exact candidate/CI/admission, existing24prefix, defaults/roles, settings/scheduler
and live-worker continuity before any migration/configuration/deploy. Keep the
email flag off until schema/configuration and the bounded acceptance slot are
ready. No new migration entrypoint or arbitrary SQL job is introduced.

Rollback first disables the email loop and connection entry point/configuration
through the reviewed release path. Preserve work, evidence, tokens and old
provider grants for diagnosis; do not drop tables, erase history, delete Google
clients or destroy legacy data as an automatic rollback. An uncertain commit or
send is reconciled, never blindly repeated.

## Acceptance still required

Synthetic providers, local PostgreSQL17, CI and catalogue replays prove source
behavior only. Before claiming Phase Two operational, establish:

1. Actual hosted Google identity/scope and production/personal-use configuration;
   successful automatic access refresh without a repeated consent ceremony.
2. One real email/thread, actual registered Admin/model evidence and one retained
   work item, with source/coverage and current budget evidence.
3. Genuine owner-facing Telegram delivery and later status/source follow-up on
   the same item, with provider/canonical/UI readback and Gmail state unchanged.
4. One later native scheduled cycle independent of a terminal invocation, with
   retained current worker/revision, last/next cycle, no duplicate tasks/messages
   and accurate remaining/held coverage.

Only then record the accepted read-only activation. Sending, drafts, filing and
mailboxes2â€“4 remain later agreed slices, not hidden additions to this release.
