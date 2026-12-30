-- Concurrent preparation is performed ONLY by the strict ordinal-27 Render rail.
-- This transaction verifies and records the fixed prepared index; it never builds,
-- repairs or drops one and cannot establish a missing migration-26 predecessor.
DO $verify$
declare actual record;
begin
  select c.relkind,pg_catalog.pg_get_indexdef(i.indexrelid) as definition,
         i.indisvalid,i.indisready,i.indislive into actual
    from pg_catalog.pg_class c
    join pg_catalog.pg_namespace n on n.oid=c.relnamespace
    left join pg_catalog.pg_index i on i.indexrelid=c.oid
   where n.nspname='app_private' and c.relname='oom_manager_case_events_generation_idx';
  if not found or actual.relkind <> 'i'
     or actual.definition is distinct from 'CREATE INDEX oom_manager_case_events_generation_idx ON app_private.oom_manager_case_events USING btree (case_id, generation, occurred_at, event_id)'
     or actual.indisvalid is distinct from true or actual.indisready is distinct from true
     or actual.indislive is distinct from true then
    raise exception 'oom_manager_generation_index_definition_or_state_mismatch';
  end if;
  if exists(select 1 from app_private.migration_log
      where migration_id='202612300001_oom_manager_event_generation_index'
        and description is distinct from 'Add the Manager case-generation event lookup index without changing retained history.') then
    raise exception 'oom_manager_generation_index_migration_log_mismatch';
  end if;
end;
$verify$;
insert into app_private.migration_log(migration_id,description)
values('202612300001_oom_manager_event_generation_index',
 'Add the Manager case-generation event lookup index without changing retained history.')
on conflict(migration_id) do nothing;
