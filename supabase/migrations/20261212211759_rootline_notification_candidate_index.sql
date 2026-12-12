-- Additive: the existing shared runner prepares the exact index CONCURRENTLY.
-- This transaction only verifies and records it. Retain index on source rollback.
DO $verify$
DECLARE definition text; valid boolean; ready boolean; live boolean;
BEGIN
    SELECT pg_catalog.pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready, i.indislive
      INTO definition, valid, ready, live
      FROM pg_catalog.pg_index i
     WHERE i.indexrelid=pg_catalog.to_regclass('public.idx_rootline_notification_candidate_created');
    IF definition IS DISTINCT FROM 'CREATE INDEX idx_rootline_notification_candidate_created ON public.sam_live_stock_conversation_review_events USING btree (event_source, created_at, review_event_id) WHERE (((review_json -> ''rootline_execution''::text) ->> ''action''::text) = ANY (ARRAY[''mark_active''::text, ''record_completed''::text, ''mark_auxiliary_active''::text, ''record_auxiliary_completed''::text, ''record_auxiliary_control_pulse_stopped''::text, ''mark_borehole_active''::text, ''record_borehole_completed''::text, ''record_eskom_completed''::text]))'
       OR valid IS DISTINCT FROM true OR ready IS DISTINCT FROM true
       OR live IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'rootline_notification_candidate_index_definition_or_state_mismatch';
    END IF;
    IF EXISTS (SELECT 1 FROM app_private.migration_log
                WHERE migration_id='20261212211759_rootline_notification_candidate_index'
                  AND description IS DISTINCT FROM 'Add exact outer transition notification candidate index; preserve epoch, full history, notification policy and timestamp tie ordering.') THEN
        RAISE EXCEPTION 'rootline_notification_candidate_index_migration_log_mismatch';
    END IF;
END
$verify$;
INSERT INTO app_private.migration_log(migration_id,description)
VALUES ('20261212211759_rootline_notification_candidate_index', 'Add exact outer transition notification candidate index; preserve epoch, full history, notification policy and timestamp tie ordering.')
ON CONFLICT (migration_id) DO NOTHING;
