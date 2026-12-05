-- Additive: existing shared runner prepares the exact index CONCURRENTLY.
-- This transaction only verifies and records it. Retain index on source rollback.
DO $verify$
DECLARE definition text; valid boolean; ready boolean; live boolean;
BEGIN
    SELECT pg_catalog.pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready, i.indislive
      INTO definition, valid, ready, live
      FROM pg_catalog.pg_index i
     WHERE i.indexrelid=pg_catalog.to_regclass('public.idx_rootline_zone_containment_created');
    IF definition IS DISTINCT FROM 'CREATE INDEX idx_rootline_zone_containment_created ON public.sam_live_stock_conversation_review_events USING btree ((((review_json -> ''rootline_execution''::text) ->> ''zone_id''::text)), created_at DESC) WHERE ((event_source = ''rootline_irrigation_execution''::text) AND (((review_json -> ''rootline_execution''::text) ->> ''action''::text) = ANY (ARRAY[''contain_zone''::text, ''release_zone_containment''::text])))'
       OR valid IS DISTINCT FROM true OR ready IS DISTINCT FROM true
       OR live IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'rootline_zone_containment_index_definition_or_state_mismatch';
    END IF;
    IF EXISTS (SELECT 1 FROM app_private.migration_log
                WHERE migration_id='20261205073141_rootline_zone_containment_index'
                  AND description IS DISTINCT FROM 'Add exact zone containment lookup index; preserve holds, release records and terminal proof resolution.') THEN
        RAISE EXCEPTION 'rootline_zone_containment_index_migration_log_mismatch';
    END IF;
END
$verify$;
INSERT INTO app_private.migration_log(migration_id,description)
VALUES ('20261205073141_rootline_zone_containment_index', 'Add exact zone containment lookup index; preserve holds, release records and terminal proof resolution.')
ON CONFLICT (migration_id) DO NOTHING;
