-- Additive: existing shared runner prepares the exact index CONCURRENTLY.
-- This transaction only verifies and records it. Retain index on source rollback.
DO $verify$
DECLARE definition text; valid boolean; ready boolean; live boolean;
BEGIN
    SELECT pg_catalog.pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready, i.indislive
      INTO definition, valid, ready, live
      FROM pg_catalog.pg_index i
     WHERE i.indexrelid=pg_catalog.to_regclass('public.idx_rootline_parent_history_created');
    IF definition IS DISTINCT FROM 'CREATE INDEX idx_rootline_parent_history_created ON public.sam_live_stock_conversation_review_events USING btree (created_at, review_event_id) WHERE ((event_source = ''rootline_irrigation_execution''::text) AND (((review_json -> ''rootline_execution''::text) ->> ''action''::text) = ANY (ARRAY[''record_eligibility''::text, ''claim_before_on''::text, ''mark_active''::text, ''record_completed''::text, ''record_job_resolution''::text, ''contain_zone''::text, ''record_ambiguous_shutdown''::text, ''record_claim_recovery''::text, ''record_execution_not_dispatched''::text, ''record_on_outcome''::text])))'
       OR valid IS DISTINCT FROM true OR ready IS DISTINCT FROM true
       OR live IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'rootline_parent_history_index_definition_or_state_mismatch';
    END IF;
    IF EXISTS (SELECT 1 FROM app_private.migration_log
                WHERE migration_id='20261203155813_rootline_parent_history_index'
                  AND description IS DISTINCT FROM 'Add exact parent irrigation history partial index; preserve all accounting rows, receipt proofs and chronological ordering.') THEN
        RAISE EXCEPTION 'rootline_parent_history_index_migration_log_mismatch';
    END IF;
END
$verify$;
INSERT INTO app_private.migration_log(migration_id,description)
VALUES ('20261203155813_rootline_parent_history_index', 'Add exact parent irrigation history partial index; preserve all accounting rows, receipt proofs and chronological ordering.')
ON CONFLICT (migration_id) DO NOTHING;
