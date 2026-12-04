-- Close direct Supabase Data API access to CHARLIE mission authority and history.
-- The application and admission reader use dedicated server-side roles.
-- No public-client policies are created; existing backend and reader grants stay intact.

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
