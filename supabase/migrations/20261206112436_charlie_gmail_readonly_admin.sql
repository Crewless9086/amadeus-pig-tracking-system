-- Connector metadata only. The existing Admin ledger remains task truth.
-- No grants, credentials, owner identities or schedule activation are installed here.
create table app_private.charlie_gmail_connections (
    binding_id text primary key references public.charlie_owner_bindings(binding_id) on delete restrict,
    mailbox text not null unique check (mailbox = 'charlnieuwendyk@gmail.com'),
    client_id_sha256 text not null check (client_id_sha256 ~ '^[0-9a-f]{64}$'),
    refresh_ciphertext text not null,
    scope text not null check (scope = 'https://www.googleapis.com/auth/gmail.readonly'),
    status text not null default 'connected' check (status in ('connected','reconnect_required','paused')),
    checkpoint jsonb not null default '{}'::jsonb check (jsonb_typeof(checkpoint) = 'object'),
    lease_id text,
    lease_until timestamptz,
    next_cycle_at timestamptz not null default now(),
    last_started_at timestamptz,
    last_completed_at timestamptz,
    last_worker_instance text not null default '',
    last_source_commit text not null default '',
    last_error_code text not null default '',
    last_coverage jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    check ((lease_id is null) = (lease_until is null))
);

create table app_private.charlie_gmail_oauth_states (
    state_sha256 text primary key check (state_sha256 ~ '^[0-9a-f]{64}$'),
    binding_id text not null references public.charlie_owner_bindings(binding_id) on delete restrict,
    session_sha256 text not null check (session_sha256 ~ '^[0-9a-f]{64}$'),
    config_sha256 text not null check (config_sha256 ~ '^[0-9a-f]{64}$'),
    verifier_ciphertext text not null,
    expires_at timestamptz not null,
    consumed_at timestamptz,
    created_at timestamptz not null default now()
);

create table public.charlie_email_sources (
    binding_id text not null references public.charlie_owner_bindings(binding_id) on delete restrict,
    mailbox text not null check (mailbox = 'charlnieuwendyk@gmail.com'),
    thread_id text not null,
    latest_message_id text,
    latest_message_at timestamptz,
    source_sha256 text,
    message_ids jsonb not null default '[]'::jsonb check (jsonb_typeof(message_ids) = 'array'),
    status text not null default 'pending' check (status in ('pending','assessed','held')),
    hold_reason text not null default '',
    assessment jsonb not null default '{}'::jsonb,
    work_item_id text unique references public.charlie_admin_work_items(work_item_id) on delete restrict,
    last_observed_at timestamptz not null default now(),
    last_assessed_at timestamptz,
    updated_at timestamptz not null default now(),
    primary key (binding_id, mailbox, thread_id)
);
create index idx_charlie_email_sources_pending on public.charlie_email_sources(binding_id, updated_at)
    where status in ('pending','held');

alter table app_private.charlie_gmail_connections enable row level security;
alter table app_private.charlie_gmail_oauth_states enable row level security;
alter table public.charlie_email_sources enable row level security;
revoke all on table app_private.charlie_gmail_connections, app_private.charlie_gmail_oauth_states,
    public.charlie_email_sources from public, anon, authenticated;

-- Protect the existing private intake/delivery rails before email-derived material.
alter table public.charlie_owner_bindings enable row level security;
alter table public.charlie_conversation_threads enable row level security;
alter table public.charlie_conversation_messages enable row level security;
alter table public.charlie_owner_intents enable row level security;
alter table public.charlie_tool_executions enable row level security;
alter table public.charlie_notification_outbox enable row level security;
revoke all on table public.charlie_owner_bindings, public.charlie_conversation_threads, public.charlie_conversation_messages, public.charlie_owner_intents, public.charlie_tool_executions, public.charlie_notification_outbox from public, anon, authenticated;

comment on table app_private.charlie_gmail_connections is
    'Owner-bound Gmail readonly connector; encrypted offline refresh token, coverage checkpoint and singleton cycle lease. No public API access.';
comment on table public.charlie_email_sources is
    'Gmail account/thread/message provenance and intake coverage; tasks and completion remain in charlie_admin_work_items.';

insert into app_private.migration_log(migration_id, description)
values ('20261206112436_charlie_gmail_readonly_admin', 'Add private Gmail readonly connector custody and source-linked Admin intake metadata.');
