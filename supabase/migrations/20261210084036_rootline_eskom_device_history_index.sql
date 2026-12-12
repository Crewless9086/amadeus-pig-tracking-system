-- Additive: the existing shared runner prepares the exact index CONCURRENTLY.
-- This transaction only verifies and records it. Retain index on source rollback.
DO $verify$
DECLARE definition text; valid boolean; ready boolean; live boolean;
BEGIN
    SELECT pg_catalog.pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready, i.indislive
      INTO definition, valid, ready, live
      FROM pg_catalog.pg_index i
     WHERE i.indexrelid=pg_catalog.to_regclass('public.idx_rootline_eskom_device_created');
    IF definition IS DISTINCT FROM 'CREATE INDEX idx_rootline_eskom_device_created ON public.sam_live_stock_conversation_review_events USING btree ((((review_json -> ''rootline_execution''::text) ->> ''device_key''::text)), created_at, review_event_id) WHERE ((event_source = ''rootline_irrigation_execution''::text) AND (((review_json -> ''rootline_execution''::text) ->> ''device_key''::text) IS NOT NULL))'
       OR valid IS DISTINCT FROM true OR ready IS DISTINCT FROM true
       OR live IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'rootline_eskom_device_history_index_definition_or_state_mismatch';
    END IF;
    SELECT pg_catalog.pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready, i.indislive
      INTO definition, valid, ready, live
      FROM pg_catalog.pg_index i
     WHERE i.indexrelid=pg_catalog.to_regclass('public.idx_rootline_eskom_completed_execution');
    IF definition IS DISTINCT FROM 'CREATE INDEX idx_rootline_eskom_completed_execution ON public.sam_live_stock_conversation_review_events USING btree ((((review_json -> ''rootline_execution''::text) ->> ''execution_id''::text))) WHERE ((event_source = ''rootline_irrigation_execution''::text) AND (((review_json -> ''rootline_execution''::text) ->> ''action''::text) = ''record_eskom_completed''::text))'
       OR valid IS DISTINCT FROM true OR ready IS DISTINCT FROM true
       OR live IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'rootline_eskom_completion_index_definition_or_state_mismatch';
    END IF;
    IF EXISTS (SELECT 1 FROM app_private.migration_log
                WHERE migration_id='20261210084036_rootline_eskom_device_history_index'
                  AND description IS DISTINCT FROM 'Add exact Eskom device-history and completion-identity lookup indexes; preserve all per-device actions, legacy completion matches and chronological history.') THEN
        RAISE EXCEPTION 'rootline_eskom_device_history_index_migration_log_mismatch';
    END IF;
END
$verify$;
INSERT INTO app_private.migration_log(migration_id,description)
VALUES ('20261210084036_rootline_eskom_device_history_index', 'Add exact Eskom device-history and completion-identity lookup indexes; preserve all per-device actions, legacy completion matches and chronological history.')
ON CONFLICT (migration_id) DO NOTHING;
