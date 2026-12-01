-- Additive: existing shared runner prepares the exact index CONCURRENTLY.
-- This transaction only verifies and records it. Retain index on source rollback.
DO $verify$
DECLARE definition text; valid boolean; ready boolean; live boolean;
BEGIN
    SELECT pg_catalog.pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready, i.indislive
      INTO definition, valid, ready, live
      FROM pg_catalog.pg_index i
     WHERE i.indexrelid=pg_catalog.to_regclass('public.idx_rootline_notification_transition_delivery');
    IF definition IS DISTINCT FROM 'CREATE INDEX idx_rootline_notification_transition_delivery ON public.sam_live_stock_conversation_review_events USING btree (event_source, (((review_json -> ''rootline_execution''::text) ->> ''transition_event_id''::text)), ((COALESCE(((review_json -> ''rootline_execution''::text) ->> ''delivery_confirmed''::text), ''false''::text) = ''true''::text)) DESC, created_at DESC, review_event_id DESC) WHERE (((review_json -> ''rootline_execution''::text) ->> ''action''::text) = ''record_notification_delivery''::text)'
       OR valid IS DISTINCT FROM true OR ready IS DISTINCT FROM true
       OR live IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'rootline_notification_transition_index_definition_or_state_mismatch';
    END IF;
    IF EXISTS (SELECT 1 FROM app_private.migration_log
                WHERE migration_id='20261201194000_rootline_notification_transition_index'
                  AND description IS DISTINCT FROM 'Add exact transition delivery lookup index; preserve confirmed-first precedence, ambiguous suppression and full notification history.') THEN
        RAISE EXCEPTION 'rootline_notification_transition_index_migration_log_mismatch';
    END IF;
END
$verify$;
INSERT INTO app_private.migration_log(migration_id,description)
VALUES ('20261201194000_rootline_notification_transition_index', 'Add exact transition delivery lookup index; preserve confirmed-first precedence, ambiguous suppression and full notification history.')
ON CONFLICT (migration_id) DO NOTHING;
