-- Removes what install-triggers.sql created. Restart the engine after it.
DROP FUNCTION IF EXISTS public.hasura_table_changed_trigger_func() CASCADE;
