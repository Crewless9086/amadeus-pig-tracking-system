create table if not exists public.charlie_admin_work_items (
    work_item_id text primary key,
    binding_id text not null references public.charlie_owner_bindings(binding_id) on delete cascade,
    source_message_id text not null unique references public.charlie_conversation_messages(message_id) on delete restrict,
    title text not null check (length(title) between 1 and 500),
    details text not null default '',
    status text not null default 'open' check (status in ('open','in_progress','waiting_owner','waiting_external','done','cancelled')),
    assigned_agent text not null default 'charlie',
    next_action text not null default '',
    due_at timestamptz,
    completion_note text not null default '',
    worker_result jsonb not null default '{}'::jsonb,
    evidence jsonb not null default '{}'::jsonb,
    worker_run_id text,
    completed_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create index if not exists idx_charlie_admin_work_binding_status_updated
    on public.charlie_admin_work_items(binding_id, status, updated_at desc);
create index if not exists idx_charlie_admin_work_due
    on public.charlie_admin_work_items(due_at)
    where due_at is not null and status in ('open','in_progress','waiting_owner','waiting_external');

alter table public.charlie_admin_work_items enable row level security;
revoke all on table public.charlie_admin_work_items from public, anon, authenticated;
comment on table public.charlie_admin_work_items is
    'Private CHARLIE owner work ledger. Access is through the authenticated CHARLIE backend only.';

insert into app_private.migration_log (migration_id, description)
values ('202612040001_create_charlie_admin_work_items', 'Add the first CHARLIE Admin release durable private work ledger.')
on conflict (migration_id) do nothing;

