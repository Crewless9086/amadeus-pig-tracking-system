-- Source-only migration; filename created by Supabase CLI 3.7.0.
-- SQL authored from the reviewed private worker-state proposal; not applied.
-- Source contract: immutable 14ab69c3b900420832cccfb14af005582cd463b0.
-- No seed, activation, policy, public API, function, trigger or privilege grant.
-- Existing app_private schema, owner-binding and policy tables must exist.
-- Fail on an existing relation: do not conceal an incompatible prior schema.


create table app_private.charlie_executive_worker_state (
    binding_id text primary key
        references public.charlie_owner_bindings(binding_id) on delete restrict,
    worker_key text not null default 'charlie-ceo-v1'
        check (worker_key = 'charlie-ceo-v1'),
    enabled boolean not null default false,
    activated_at timestamptz,
    constraint charlie_ceo_activation_required check (not enabled or activated_at is not null),
    policy_id text not null
        references public.charlie_delegation_policies(policy_id) on delete restrict,
    policy_scope_sha256 text not null
        check (policy_scope_sha256 ~ '^[0-9a-f]{64}$'),
    expected_service_id text not null
        check (length(expected_service_id) between 5 and 128
            and expected_service_id ~ '^srv-[a-z0-9]+$'),
    expected_source_revision text not null
        check (expected_source_revision ~ '^[0-9a-f]{40}$'),

    next_tick_at timestamptz not null default clock_timestamp(),
    next_sweep_at timestamptz not null default clock_timestamp(),
    wake_pending boolean not null default false,

    generation bigint not null default 0 check (generation >= 0),
    lease_id uuid,
    owner_instance_id text
        check (owner_instance_id is null or
            (length(owner_instance_id) between 5 and 200
                and owner_instance_id ~ '^srv-[a-z0-9-]+$')),
    owner_process_nonce uuid,
    claimed_at timestamptz,
    heartbeat_at timestamptz,
    lease_until timestamptz,
    cycle_deadline_at timestamptz,

    last_cycle_id uuid,
    last_completed_at timestamptz,
    last_status text not null default 'never_run'
        check (last_status in
            ('never_run', 'succeeded', 'partial', 'failed', 'expired', 'lease_lost')),
    last_error_code text not null default ''
        check (last_error_code in
            ('', 'worker_identity_denied', 'owner_binding_inactive',
             'policy_scope_denied', 'policy_revoked', 'budget_held',
             'source_unavailable', 'cycle_deadline_exceeded', 'lease_expired',
             'lease_lost', 'db_unavailable', 'delivery_uncertain',
             'cycle_internal_failure')),
    last_result_json jsonb not null default '{}'::jsonb,
    consecutive_failures integer not null default 0
        check (consecutive_failures between 0 and 1000000),
    updated_at timestamptz not null default clock_timestamp(),

    constraint charlie_ceo_lease_shape check (
        (lease_id is null and owner_instance_id is null
            and owner_process_nonce is null and lease_until is null
            and cycle_deadline_at is null)
        or
        (lease_id is not null and owner_instance_id is not null
            and owner_process_nonce is not null and claimed_at is not null
            and heartbeat_at is not null and lease_until is not null
            and cycle_deadline_at is not null and generation > 0
            and claimed_at <= heartbeat_at and heartbeat_at <= lease_until
            and claimed_at < cycle_deadline_at
            and cycle_deadline_at <= lease_until
            and cycle_deadline_at <= claimed_at + interval '90 seconds'
            and lease_until <= claimed_at + interval '120 seconds')
    ),
    constraint charlie_ceo_result_shape check (
        jsonb_typeof(last_result_json) = 'object'
        and octet_length(last_result_json::text) <= 2048
        and (last_result_json - array[
            'processed_count', 'deferred_count', 'failed_count',
            'blocked_count', 'notification_queued_count', 'result_sha256'
        ]::text[]) = '{}'::jsonb
    ),
    constraint charlie_ceo_processed_count check (
        not (last_result_json ? 'processed_count') or
        (jsonb_typeof(last_result_json->'processed_count') = 'number'
            and last_result_json->>'processed_count' ~ '^(0|[1-9][0-9]{0,5})$')
    ),
    constraint charlie_ceo_deferred_count check (
        not (last_result_json ? 'deferred_count') or
        (jsonb_typeof(last_result_json->'deferred_count') = 'number'
            and last_result_json->>'deferred_count' ~ '^(0|[1-9][0-9]{0,5})$')
    ),
    constraint charlie_ceo_failed_count check (
        not (last_result_json ? 'failed_count') or
        (jsonb_typeof(last_result_json->'failed_count') = 'number'
            and last_result_json->>'failed_count' ~ '^(0|[1-9][0-9]{0,5})$')
    ),
    constraint charlie_ceo_blocked_count check (
        not (last_result_json ? 'blocked_count') or
        (jsonb_typeof(last_result_json->'blocked_count') = 'number'
            and last_result_json->>'blocked_count' ~ '^(0|[1-9][0-9]{0,5})$')
    ),
    constraint charlie_ceo_notification_count check (
        not (last_result_json ? 'notification_queued_count') or
        (jsonb_typeof(last_result_json->'notification_queued_count') = 'number'
            and last_result_json->>'notification_queued_count' ~ '^(0|[1-9][0-9]{0,5})$')
    ),
    constraint charlie_ceo_result_digest check (
        not (last_result_json ? 'result_sha256') or
        (jsonb_typeof(last_result_json->'result_sha256') = 'string'
            and last_result_json->>'result_sha256' ~ '^[0-9a-f]{64}$')
    )
);

alter table app_private.charlie_executive_worker_state enable row level security;
revoke all on table app_private.charlie_executive_worker_state
    from public, anon, authenticated, service_role;

comment on table app_private.charlie_executive_worker_state is
    'Private fixed-per-owner CHARLIE CEO scheduler lease and bounded telemetry only. Disabled by default. No task, delivery, policy grant or activation queue. Existing backend database-role custody must be verified separately before use.';
comment on column app_private.charlie_executive_worker_state.activated_at is
    'Explicit first activation boundary set from database time in the reviewed enable transaction. Never infer it from row creation or restart; scheduled slots before this boundary are ineligible.';
comment on column app_private.charlie_executive_worker_state.policy_scope_sha256 is
    'Digest of the explicitly validated owner-bound CEO policy scope. A matching digest does not grant authority: enabled/expiry/tier/limits/current owner and exact resource/capability/goal scope must be rechecked by hosted code.';
comment on column app_private.charlie_executive_worker_state.generation is
    'Incremented only on a successful new claim. Every heartbeat, mutation fence and finish must match generation, lease UUID and instance/process incarnation.';
comment on column app_private.charlie_executive_worker_state.last_result_json is
    'Allowlisted nonnegative integer counts and optional lowercase SHA-256 only. No private text, source rows, mail, raw responses, credentials or inferred business-completion state.';

-- SOURCE-ONLY addendum; not applied. Parent merges into its reviewed transaction.
-- Before apply: catalog-qualify the installed status constraint name/expression;
-- require the original five-value status CHECK and the expected source table/index.
-- The source-generated name below is NOT an assertion of its actual installed name.
-- One atomic ALTER validates every existing row. Unexpected reserved-family history
-- aborts without rewriting any row. No NOT VALID, data migration, grants or default change.
ALTER TABLE public.charlie_notification_outbox
 DROP CONSTRAINT charlie_notification_outbox_status_check,
 ADD CONSTRAINT charlie_notification_outbox_status_check
 CHECK (status IN ('pending','sending','sent','failed','dead_letter','ceo_pending','ceo_failed')),
 ADD CONSTRAINT charlie_notification_outbox_ceo_lane_check
 CHECK (
  (event_type IN ('private_ceo_follow_up','private_ceo_brief','private_ceo_weekly_review')
    AND status IN ('ceo_pending','ceo_failed','sending','sent','dead_letter'))
  OR
  (left(event_type,12)<>'private_ceo_'
    AND status IN ('pending','failed','sending','sent','dead_letter'))
 );

insert into app_private.migration_log(migration_id, description)
values ('20261220151442_charlie_executive_worker_state',
    'Add disabled owner-fenced CEO supervision and isolate its existing-outbox delivery statuses.');
