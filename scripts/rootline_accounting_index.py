"""Closed reviewed concurrent-index contracts shared by both migration runners."""
from psycopg.pq import TransactionStatus

MIGRATION_ID = "20261116211107_rootline_accounting_nonzero_window_index"
INDEX_NAME = "idx_sam_review_budget_nonzero_window"
TABLE_NAME = "public.sam_live_stock_conversation_review_events"
DESCRIPTION = "Add exact nonzero request-accounting window index; preserve canonical ledger and charging semantics."
EXPECTED_DEFINITION = ("CREATE INDEX " + INDEX_NAME + " ON " + TABLE_NAME
    + " USING btree (chatwoot_conversation_id, event_source, created_at) WHERE "
    + "(((review_json #>> '{ewelink_request_budget,attempt_units}'::text[]) COLLATE \"C\") IS DISTINCT FROM '0'::text)")
CREATE_SQL = ("CREATE INDEX CONCURRENTLY " + INDEX_NAME + " ON " + TABLE_NAME
    + " (chatwoot_conversation_id, event_source, created_at) WHERE "
    + "(review_json #>> '{ewelink_request_budget,attempt_units}') COLLATE \"C\" IS DISTINCT FROM '0'")

RESTORATION_MIGRATION_ID = '20261120182628_rootline_ewelink_restoration_scope_index'
RESTORATION_INDEX_NAME = 'idx_rootline_ewelink_restoration_scope_created'
RESTORATION_DESCRIPTION = 'Add exact provider-failure and restoration scope indexes; preserve outage identity and canonical receipt semantics.'
RESTORATION_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_ewelink_restoration_scope_created ON public.sam_live_stock_conversation_review_events USING btree (chatwoot_conversation_id, ((((review_json -> 'ewelink_request_budget'::text) -> 'detail'::text) ->> 'scope'::text)), created_at DESC, review_event_id DESC) WHERE ((event_source = 'rootline_provider_availability'::text) AND (((review_json -> 'ewelink_request_budget'::text) ->> 'action'::text) = 'complete_snapshot_restored_availability'::text))"
RESTORATION_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_ewelink_restoration_scope_created\nON public.sam_live_stock_conversation_review_events\n    (chatwoot_conversation_id,\n     ((review_json->'ewelink_request_budget'->'detail'->>'scope')),\n     created_at DESC, review_event_id DESC)\nWHERE event_source = 'rootline_provider_availability'\n  AND review_json->'ewelink_request_budget'->>'action' =\n      'complete_snapshot_restored_availability'"
FAILURE_INDEX_NAME = 'idx_rootline_ewelink_failure_scope_created'
FAILURE_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_ewelink_failure_scope_created ON public.sam_live_stock_conversation_review_events USING btree (chatwoot_conversation_id, ((((review_json -> 'ewelink_request_budget'::text) -> 'detail'::text) ->> 'scope'::text)), created_at, review_event_id) WHERE ((event_source = 'rootline_provider_availability'::text) AND (((review_json -> 'ewelink_request_budget'::text) ->> 'action'::text) = ANY (ARRAY['request_completed'::text, 'snapshot_validation_failed'::text])) AND ((((((review_json -> 'ewelink_request_budget'::text) -> 'state'::text) -> 'scopes'::text) -> (((review_json -> 'ewelink_request_budget'::text) -> 'detail'::text) ->> 'scope'::text)) ->> 'category'::text) IS NOT NULL))"
FAILURE_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_ewelink_failure_scope_created\nON public.sam_live_stock_conversation_review_events\n    (chatwoot_conversation_id,\n     ((review_json->'ewelink_request_budget'->'detail'->>'scope')),\n     created_at, review_event_id)\nWHERE event_source = 'rootline_provider_availability'\n  AND review_json->'ewelink_request_budget'->>'action' IN\n      ('request_completed','snapshot_validation_failed')\n  AND review_json->'ewelink_request_budget'->'state'->'scopes'\n      ->(review_json->'ewelink_request_budget'->'detail'->>'scope')->>'category' IS NOT NULL"
CAMP_MIGRATION_ID = '20261127181319_rootline_camp_inventory_index'
CAMP_DESCRIPTION = 'Add exact camp inventory partial index; retain malformed envelopes, full history and outstanding shutdown ownership.'
CAMP_INDEX_NAME = 'idx_rootline_camp_inventory_created'
CAMP_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_camp_inventory_created ON public.sam_live_stock_conversation_review_events USING btree (created_at DESC, review_event_id DESC) WHERE ((event_source = 'rootline_irrigation_execution'::text) AND ((jsonb_typeof((review_json -> 'rootline_execution'::text)) IS DISTINCT FROM 'object'::text) OR (jsonb_typeof(((review_json -> 'rootline_execution'::text) -> 'action'::text)) IS DISTINCT FROM 'string'::text) OR (((review_json -> 'rootline_execution'::text) ->> 'action'::text) = ANY (ARRAY['claim_before_on'::text, 'contain_zone'::text, 'mark_active'::text, 'mark_stopping'::text, 'record_ambiguous_shutdown'::text, 'record_auxiliary_on_outcome'::text, 'record_claim_recovery'::text, 'record_completed'::text, 'record_execution_not_dispatched'::text, 'record_on_outcome'::text]))))"
CAMP_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_camp_inventory_created on public.sam_live_stock_conversation_review_events (created_at desc,review_event_id desc) where event_source='rootline_irrigation_execution' and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object' or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string' or review_json->'rootline_execution'->>'action'=any(ARRAY['claim_before_on','contain_zone','mark_active','mark_stopping','record_ambiguous_shutdown','record_auxiliary_on_outcome','record_claim_recovery','record_completed','record_execution_not_dispatched','record_on_outcome']::text[]))"
AUXILIARY_MIGRATION_ID = '20261128085309_rootline_auxiliary_inventory_index'
AUXILIARY_DESCRIPTION = 'Add exact auxiliary inventory partial index; retain malformed envelopes, full history and outstanding shutdown ownership.'
AUXILIARY_INDEX_NAME = 'idx_rootline_auxiliary_inventory_created'
AUXILIARY_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_auxiliary_inventory_created ON public.sam_live_stock_conversation_review_events USING btree (created_at DESC, review_event_id DESC) WHERE ((event_source = 'rootline_irrigation_execution'::text) AND ((jsonb_typeof((review_json -> 'rootline_execution'::text)) IS DISTINCT FROM 'object'::text) OR (jsonb_typeof(((review_json -> 'rootline_execution'::text) -> 'action'::text)) IS DISTINCT FROM 'string'::text) OR (((review_json -> 'rootline_execution'::text) ->> 'action'::text) = ANY (ARRAY['claim_auxiliary_before_on'::text, 'claim_auxiliary_dispatch'::text, 'claim_auxiliary_off_attempt'::text, 'contain_auxiliary_device'::text, 'mark_auxiliary_active'::text, 'record_auxiliary_completed'::text, 'record_auxiliary_control_pulse_stopped'::text, 'record_auxiliary_off_outcome'::text, 'record_auxiliary_on_outcome'::text, 'record_auxiliary_startup_aborted'::text, 'record_execution_not_dispatched'::text, 'record_on_outcome'::text]))))"
AUXILIARY_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_auxiliary_inventory_created on public.sam_live_stock_conversation_review_events (created_at desc,review_event_id desc) where event_source='rootline_irrigation_execution' and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object' or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string' or review_json->'rootline_execution'->>'action'=any(ARRAY['claim_auxiliary_before_on','claim_auxiliary_dispatch','claim_auxiliary_off_attempt','contain_auxiliary_device','mark_auxiliary_active','record_auxiliary_completed','record_auxiliary_control_pulse_stopped','record_auxiliary_off_outcome','record_auxiliary_on_outcome','record_auxiliary_startup_aborted','record_execution_not_dispatched','record_on_outcome']::text[]))"
NOTIFICATION_MIGRATION_ID = '20261201194000_rootline_notification_transition_index'
NOTIFICATION_DESCRIPTION = 'Add exact transition delivery lookup index; preserve confirmed-first precedence, ambiguous suppression and full notification history.'
NOTIFICATION_INDEX_NAME = 'idx_rootline_notification_transition_delivery'
NOTIFICATION_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_notification_transition_delivery ON public.sam_live_stock_conversation_review_events USING btree (event_source, (((review_json -> 'rootline_execution'::text) ->> 'transition_event_id'::text)), ((COALESCE(((review_json -> 'rootline_execution'::text) ->> 'delivery_confirmed'::text), 'false'::text) = 'true'::text)) DESC, created_at DESC, review_event_id DESC) WHERE (((review_json -> 'rootline_execution'::text) ->> 'action'::text) = 'record_notification_delivery'::text)"
NOTIFICATION_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_notification_transition_delivery ON public.sam_live_stock_conversation_review_events (event_source, ((review_json->'rootline_execution'->>'transition_event_id')), ((coalesce(review_json->'rootline_execution'->>'delivery_confirmed','false')='true')) DESC, created_at DESC, review_event_id DESC) WHERE review_json->'rootline_execution'->>'action'='record_notification_delivery'"
BOREHOLE_MIGRATION_ID = '20261203090000_rootline_borehole_inventory_index'
BOREHOLE_INDEX_NAME = 'idx_rootline_borehole_inventory_created'
BOREHOLE_DESCRIPTION = 'Add exact borehole inventory partial index; retain malformed envelopes, full history and outstanding shutdown ownership.'
BOREHOLE_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_borehole_inventory_created ON public.sam_live_stock_conversation_review_events USING btree (created_at DESC, review_event_id DESC) WHERE ((event_source = 'rootline_irrigation_execution'::text) AND ((jsonb_typeof((review_json -> 'rootline_execution'::text)) IS DISTINCT FROM 'object'::text) OR (jsonb_typeof(((review_json -> 'rootline_execution'::text) -> 'action'::text)) IS DISTINCT FROM 'string'::text) OR (((review_json -> 'rootline_execution'::text) ->> 'action'::text) = ANY (ARRAY['claim_borehole_before_on'::text, 'claim_borehole_off_attempt'::text, 'contain_borehole'::text, 'mark_borehole_active'::text, 'record_borehole_aborted'::text, 'record_borehole_completed'::text, 'record_borehole_on_outcome'::text, 'record_execution_not_dispatched'::text]))))"
BOREHOLE_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_borehole_inventory_created on public.sam_live_stock_conversation_review_events (created_at desc,review_event_id desc) where event_source='rootline_irrigation_execution' and (jsonb_typeof(review_json->'rootline_execution') is distinct from 'object' or jsonb_typeof(review_json->'rootline_execution'->'action') is distinct from 'string' or review_json->'rootline_execution'->>'action'=any(ARRAY['claim_borehole_before_on','claim_borehole_off_attempt','contain_borehole','mark_borehole_active','record_borehole_aborted','record_borehole_completed','record_borehole_on_outcome','record_execution_not_dispatched']::text[]))"
PARENT_HISTORY_MIGRATION_ID = '20261203155813_rootline_parent_history_index'
PARENT_HISTORY_INDEX_NAME = 'idx_rootline_parent_history_created'
PARENT_HISTORY_DESCRIPTION = 'Add exact parent irrigation history partial index; preserve all accounting rows, receipt proofs and chronological ordering.'
PARENT_HISTORY_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_parent_history_created ON public.sam_live_stock_conversation_review_events USING btree (created_at, review_event_id) WHERE ((event_source = 'rootline_irrigation_execution'::text) AND (((review_json -> 'rootline_execution'::text) ->> 'action'::text) = ANY (ARRAY['record_eligibility'::text, 'claim_before_on'::text, 'mark_active'::text, 'record_completed'::text, 'record_job_resolution'::text, 'contain_zone'::text, 'record_ambiguous_shutdown'::text, 'record_claim_recovery'::text, 'record_execution_not_dispatched'::text, 'record_on_outcome'::text])))"
PARENT_HISTORY_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_parent_history_created on public.sam_live_stock_conversation_review_events (created_at,review_event_id) where event_source='rootline_irrigation_execution' and review_json->'rootline_execution'->>'action'=any(ARRAY['record_eligibility','claim_before_on','mark_active','record_completed','record_job_resolution','contain_zone','record_ambiguous_shutdown','record_claim_recovery','record_execution_not_dispatched','record_on_outcome']::text[])"
CONTAINMENT_MIGRATION_ID = '20261205073141_rootline_zone_containment_index'
CONTAINMENT_INDEX_NAME = 'idx_rootline_zone_containment_created'
CONTAINMENT_DESCRIPTION = 'Add exact zone containment lookup index; preserve holds, release records and terminal proof resolution.'
CONTAINMENT_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_zone_containment_created ON public.sam_live_stock_conversation_review_events USING btree ((((review_json -> 'rootline_execution'::text) ->> 'zone_id'::text)), created_at DESC) WHERE ((event_source = 'rootline_irrigation_execution'::text) AND (((review_json -> 'rootline_execution'::text) ->> 'action'::text) = ANY (ARRAY['contain_zone'::text, 'release_zone_containment'::text])))"
CONTAINMENT_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_zone_containment_created ON public.sam_live_stock_conversation_review_events (((review_json->'rootline_execution'->>'zone_id')),created_at DESC) WHERE event_source='rootline_irrigation_execution' AND review_json->'rootline_execution'->>'action' IN ('contain_zone','release_zone_containment')"
REASSESSMENT_MIGRATION_ID = '20261205104721_rootline_reassessment_pending_index'
REASSESSMENT_INDEX_NAME = 'idx_rootline_reassessment_pending_created'
REASSESSMENT_DESCRIPTION = 'Add exact pending reassessment lookup index; preserve pending and ambiguous delivery states and canonical history.'
REASSESSMENT_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_reassessment_pending_created ON public.sam_live_stock_conversation_review_events USING btree (created_at DESC, review_event_id DESC) WHERE ((event_source = 'oom_sakkie_rootline_reassessment'::text) AND (((review_json -> 'rootline_reassessment'::text) ->> 'delivery_state'::text) = ANY (ARRAY['pending'::text, 'ambiguous'::text])))"
REASSESSMENT_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_reassessment_pending_created\nON public.sam_live_stock_conversation_review_events (created_at DESC, review_event_id DESC)\nWHERE event_source='oom_sakkie_rootline_reassessment'\n  AND review_json->'rootline_reassessment'->>'delivery_state' IN ('pending','ambiguous')"
ESKOM_MIGRATION_ID = '20261210084036_rootline_eskom_device_history_index'
ESKOM_INDEX_NAME = 'idx_rootline_eskom_device_created'
ESKOM_DESCRIPTION = 'Add exact Eskom device-history and completion-identity lookup indexes; preserve all per-device actions, legacy completion matches and chronological history.'
ESKOM_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_eskom_device_created ON public.sam_live_stock_conversation_review_events USING btree ((((review_json -> 'rootline_execution'::text) ->> 'device_key'::text)), created_at, review_event_id) WHERE ((event_source = 'rootline_irrigation_execution'::text) AND (((review_json -> 'rootline_execution'::text) ->> 'device_key'::text) IS NOT NULL))"
ESKOM_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_eskom_device_created ON public.sam_live_stock_conversation_review_events (((review_json->'rootline_execution'->>'device_key')),created_at,review_event_id) WHERE event_source='rootline_irrigation_execution' AND review_json->'rootline_execution'->>'device_key' IS NOT NULL"
ESKOM_COMPLETED_INDEX_NAME = 'idx_rootline_eskom_completed_execution'
ESKOM_COMPLETED_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_eskom_completed_execution ON public.sam_live_stock_conversation_review_events USING btree ((((review_json -> 'rootline_execution'::text) ->> 'execution_id'::text))) WHERE ((event_source = 'rootline_irrigation_execution'::text) AND (((review_json -> 'rootline_execution'::text) ->> 'action'::text) = 'record_eskom_completed'::text))"
ESKOM_COMPLETED_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_eskom_completed_execution ON public.sam_live_stock_conversation_review_events (((review_json->'rootline_execution'->>'execution_id'))) WHERE event_source='rootline_irrigation_execution' AND review_json->'rootline_execution'->>'action'='record_eskom_completed'"
DELIVERED_MIGRATION_ID = '20261212085206_rootline_reassessment_delivered_index'
DELIVERED_INDEX_NAME = 'idx_rootline_reassessment_delivered'
DELIVERED_DESCRIPTION = 'Add exact recipient delivered-report lookup index; preserve full delivery history, timestamp ties and provider-proof semantics.'
DELIVERED_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_reassessment_delivered ON public.sam_live_stock_conversation_review_events USING btree (created_at DESC, review_event_id DESC) WHERE ((event_source = 'oom_sakkie_rootline_reassessment'::text) AND (((review_json -> 'rootline_reassessment'::text) ->> 'delivery_state'::text) = 'delivered'::text))"
DELIVERED_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_reassessment_delivered\nON public.sam_live_stock_conversation_review_events (created_at DESC, review_event_id DESC)\nWHERE event_source='oom_sakkie_rootline_reassessment'\n  AND review_json->'rootline_reassessment'->>'delivery_state'='delivered'"
NOTIFICATION_CANDIDATE_MIGRATION_ID = '20261212211759_rootline_notification_candidate_index'
NOTIFICATION_CANDIDATE_INDEX_NAME = 'idx_rootline_notification_candidate_created'
NOTIFICATION_CANDIDATE_DESCRIPTION = 'Add exact outer transition notification candidate index; preserve epoch, full history, notification policy and timestamp tie ordering.'
NOTIFICATION_CANDIDATE_ACTIONS = ('mark_active', 'record_completed', 'mark_auxiliary_active', 'record_auxiliary_completed', 'record_auxiliary_control_pulse_stopped', 'mark_borehole_active', 'record_borehole_completed', 'record_eskom_completed')
NOTIFICATION_CANDIDATE_EXPECTED_DEFINITION = "CREATE INDEX idx_rootline_notification_candidate_created ON public.sam_live_stock_conversation_review_events USING btree (event_source, created_at, review_event_id) WHERE (((review_json -> 'rootline_execution'::text) ->> 'action'::text) = ANY (ARRAY['mark_active'::text, 'record_completed'::text, 'mark_auxiliary_active'::text, 'record_auxiliary_completed'::text, 'record_auxiliary_control_pulse_stopped'::text, 'mark_borehole_active'::text, 'record_borehole_completed'::text, 'record_eskom_completed'::text]))"
NOTIFICATION_CANDIDATE_CREATE_SQL = "CREATE INDEX CONCURRENTLY idx_rootline_notification_candidate_created ON public.sam_live_stock_conversation_review_events (event_source,created_at,review_event_id) WHERE review_json->'rootline_execution'->>'action'=any(ARRAY['mark_active','record_completed','mark_auxiliary_active','record_auxiliary_completed','record_auxiliary_control_pulse_stopped','mark_borehole_active','record_borehole_completed','record_eskom_completed']::text[])"
MIGRATION_IDS = frozenset((MIGRATION_ID, RESTORATION_MIGRATION_ID, CAMP_MIGRATION_ID, AUXILIARY_MIGRATION_ID, NOTIFICATION_MIGRATION_ID, BOREHOLE_MIGRATION_ID, PARENT_HISTORY_MIGRATION_ID, CONTAINMENT_MIGRATION_ID, REASSESSMENT_MIGRATION_ID, ESKOM_MIGRATION_ID, DELIVERED_MIGRATION_ID, NOTIFICATION_CANDIDATE_MIGRATION_ID))


def _contracts(migration_id):
    if migration_id == MIGRATION_ID:
        return ((INDEX_NAME, EXPECTED_DEFINITION, CREATE_SQL, "rootline_accounting_index"),)
    if migration_id == RESTORATION_MIGRATION_ID:
        return ((RESTORATION_INDEX_NAME, RESTORATION_EXPECTED_DEFINITION,
                 RESTORATION_CREATE_SQL, "rootline_restoration_index"),
                (FAILURE_INDEX_NAME, FAILURE_EXPECTED_DEFINITION,
                 FAILURE_CREATE_SQL, "rootline_failure_index"))
    if migration_id == CAMP_MIGRATION_ID:
        return ((CAMP_INDEX_NAME, CAMP_EXPECTED_DEFINITION, CAMP_CREATE_SQL, "rootline_camp_inventory_index"),)
    if migration_id == AUXILIARY_MIGRATION_ID:
        return ((AUXILIARY_INDEX_NAME, AUXILIARY_EXPECTED_DEFINITION, AUXILIARY_CREATE_SQL, "rootline_auxiliary_inventory_index"),)
    if migration_id == NOTIFICATION_MIGRATION_ID:
        return ((NOTIFICATION_INDEX_NAME, NOTIFICATION_EXPECTED_DEFINITION, NOTIFICATION_CREATE_SQL, "rootline_notification_transition_index"),)
    if migration_id == BOREHOLE_MIGRATION_ID:
        return ((BOREHOLE_INDEX_NAME, BOREHOLE_EXPECTED_DEFINITION, BOREHOLE_CREATE_SQL, "rootline_borehole_inventory_index"),)
    if migration_id == PARENT_HISTORY_MIGRATION_ID:
        return ((PARENT_HISTORY_INDEX_NAME, PARENT_HISTORY_EXPECTED_DEFINITION, PARENT_HISTORY_CREATE_SQL, "rootline_parent_history_index"),)
    if migration_id == CONTAINMENT_MIGRATION_ID:
        return ((CONTAINMENT_INDEX_NAME, CONTAINMENT_EXPECTED_DEFINITION, CONTAINMENT_CREATE_SQL, "rootline_zone_containment_index"),)
    if migration_id == REASSESSMENT_MIGRATION_ID:
        return ((REASSESSMENT_INDEX_NAME, REASSESSMENT_EXPECTED_DEFINITION, REASSESSMENT_CREATE_SQL, "rootline_reassessment_pending_index"),)
    if migration_id == ESKOM_MIGRATION_ID:
        return ((ESKOM_INDEX_NAME, ESKOM_EXPECTED_DEFINITION, ESKOM_CREATE_SQL, "rootline_eskom_device_history_index"),
                (ESKOM_COMPLETED_INDEX_NAME, ESKOM_COMPLETED_EXPECTED_DEFINITION,
                 ESKOM_COMPLETED_CREATE_SQL, "rootline_eskom_completion_index"))
    if migration_id == DELIVERED_MIGRATION_ID:
        return ((DELIVERED_INDEX_NAME, DELIVERED_EXPECTED_DEFINITION, DELIVERED_CREATE_SQL, 'rootline_reassessment_delivered_index'),)
    if migration_id == NOTIFICATION_CANDIDATE_MIGRATION_ID:
        return ((NOTIFICATION_CANDIDATE_INDEX_NAME, NOTIFICATION_CANDIDATE_EXPECTED_DEFINITION, NOTIFICATION_CANDIDATE_CREATE_SQL, "rootline_notification_candidate_index"),)
    raise ValueError("unregistered_concurrent_index_migration")


def _verify_contract(connection, contract, *, required=True):
    index_name, definition, _create, error = contract
    row = connection.execute("""select c.relkind, pg_catalog.pg_get_indexdef(i.indexrelid),
             i.indisvalid, i.indisready, i.indislive
        from pg_catalog.pg_class c
        join pg_catalog.pg_namespace n on n.oid=c.relnamespace
        left join pg_catalog.pg_index i on i.indexrelid=c.oid
       where n.nspname='public' and c.relname=%s""", (index_name,)).fetchone()
    if row is None:
        if required:
            raise RuntimeError(error + "_missing")
        return False
    if tuple(row) != ('i', definition, True, True, True):
        raise RuntimeError(error + "_definition_or_state_mismatch")
    return True


def verify_index(connection, *, required=True, migration_id=MIGRATION_ID):
    # Do not short-circuit: a missing first index must not hide a wrong sibling.
    present = [_verify_contract(connection, contract, required=required)
               for contract in _contracts(migration_id)]
    return all(present)


def prepare_index(connection, migration_id):
    """Never commit a caller transaction or repair/drop a mismatched object."""
    if migration_id not in MIGRATION_IDS:
        return None
    contracts = _contracts(migration_id)
    error = contracts[0][3]
    if not connection.autocommit or connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError(error + "_requires_idle_autocommit")
    # Verify every existing member before any DDL, including a partial prior build.
    present = [_verify_contract(connection, contract, required=False) for contract in contracts]
    if all(present):
        return "existing_exact_valid"
    # Concurrent failures may leave an invalid index. Preserve it and stop;
    # cleanup is a separate reviewed operation, never an automatic retry/drop.
    settings = dict(connection.execute("select name, setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())
    limits = {"statement_timeout": 180000, "lock_timeout": 30000}
    bounded = {name: min(settings[name], maximum) if settings[name] else maximum
               for name, maximum in limits.items()}
    try:
        for name, milliseconds in bounded.items():
            connection.execute("select pg_catalog.set_config(%s,%s,false)", (name, str(milliseconds)))
        acknowledged = dict(connection.execute("select name, setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())
        if acknowledged != bounded:
            raise RuntimeError(error + "_timeout_not_acknowledged")
        for contract, exists in zip(contracts, present):
            if not exists:
                connection.execute(contract[2])
                _verify_contract(connection, contract)
        verify_index(connection, migration_id=migration_id)
    finally:
        # Autocommit statement failures leave the session usable. A disconnected
        # session is already contained; restoration failure remains an error.
        for name, milliseconds in settings.items():
            connection.execute("select pg_catalog.set_config(%s,%s,false)", (name, str(milliseconds)))
        restored = dict(connection.execute("select name, setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())
        if restored != settings:
            raise RuntimeError(error + "_timeout_restore_failed")
    return "created_exact_valid"
