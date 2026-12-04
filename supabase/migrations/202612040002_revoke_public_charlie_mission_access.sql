-- Close direct Supabase Data API access to CHARLIE mission authority and history.
-- The application and admission reader use dedicated server-side roles.
-- No public-client policies are created; existing backend and reader grants stay intact.

REVOKE ALL PRIVILEGES ON TABLE
    public.charlie_missions,
    public.charlie_mission_events
FROM PUBLIC, anon, authenticated;

DO $verify$
DECLARE
    table_name text;
    role_name text;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'public.charlie_missions',
        'public.charlie_mission_events'
    ]
    LOOP
        FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated']
        LOOP
            IF has_table_privilege(
                role_name,
                table_name,
                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
            ) THEN
                RAISE EXCEPTION 'public_client_privilege_remains: %:%', role_name, table_name;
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
