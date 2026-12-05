-- Close direct Supabase Data API access to CHARLIE mission authority and history.
-- The application and admission reader use dedicated server-side roles.
-- No public-client policies are created; existing backend and reader grants stay intact.

-- These transaction-local caps bound table-lock waits and the whole migration.
-- Preserve any stricter session limits supplied by the protected Render runner.
DO $timeouts$
DECLARE
    v_name text;
    v_max_ms bigint;
    v_current_ms bigint;
BEGIN
    FOR v_name, v_max_ms IN
        SELECT * FROM (VALUES
            ('lock_timeout', 3000::bigint),
            ('statement_timeout', 30000::bigint)
        ) AS timeout_limits(name, max_ms)
    LOOP
        SELECT setting::bigint INTO v_current_ms
        FROM pg_catalog.pg_settings
        WHERE name = v_name;

        IF v_current_ms IS NULL OR v_current_ms = 0 OR v_current_ms > v_max_ms THEN
            PERFORM pg_catalog.set_config(v_name, v_max_ms::text || 'ms', true);
        END IF;
    END LOOP;
END;
$timeouts$;

REVOKE ALL PRIVILEGES ON TABLE
    public.charlie_missions,
    public.charlie_mission_events
FROM PUBLIC, anon, authenticated;

DO $verify$
DECLARE
    v_table_name text;
    v_role_name text;
BEGIN
    FOREACH v_table_name IN ARRAY ARRAY[
        'charlie_missions',
        'charlie_mission_events'
    ]
    LOOP
        FOREACH v_role_name IN ARRAY ARRAY['anon', 'authenticated']
        LOOP
            IF has_table_privilege(
                v_role_name,
                format('%I.%I', 'public', v_table_name),
                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN'
            ) THEN
                RAISE EXCEPTION 'public_client_table_privilege_remains: %:%',
                    v_role_name, v_table_name;
            END IF;

            IF EXISTS (
                SELECT 1
                FROM information_schema.columns AS c
                CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES'])
                    AS p(privilege_name)
                WHERE c.table_schema = 'public'
                  AND c.table_name = v_table_name
                  AND has_column_privilege(
                      v_role_name,
                      format('%I.%I', 'public', v_table_name),
                      c.column_name,
                      p.privilege_name
                  )
            ) THEN
                RAISE EXCEPTION 'public_client_column_privilege_remains: %:%',
                    v_role_name, v_table_name;
            END IF;
        END LOOP;
    END LOOP;

    IF NOT has_table_privilege(
        'charlie_admission_reader',
        'public.charlie_missions',
        'SELECT'
    ) OR NOT has_table_privilege(
        'charlie_admission_reader',
        'public.charlie_mission_events',
        'SELECT'
    ) THEN
        RAISE EXCEPTION 'charlie_admission_reader_privilege_lost';
    END IF;
END;
$verify$;

INSERT INTO app_private.migration_log (migration_id, description)
VALUES (
    '202612040002_revoke_public_charlie_mission_access',
    'Revoke public-client table privileges from CHARLIE mission authority and history while preserving backend and admission-reader access.'
)
ON CONFLICT (migration_id) DO NOTHING;
