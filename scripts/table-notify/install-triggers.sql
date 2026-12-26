-- Makes Postgres tell the engine which table changed, for
-- HASURA_GRAPHQL_SUBSCRIPTIONS_TABLE_NOTIFY_MIN_INTERVAL (see README.md).
--
-- One notification per statement that really changed rows. Postgres delivers it only after the
-- commit, and once per transaction for each table. Safe to run again, for instance after
-- tables were added. The engine uses the triggers that exist when it connects: restart it.
\set ON_ERROR_STOP on
BEGIN;

CREATE OR REPLACE FUNCTION public.hasura_table_changed_trigger_func() RETURNS TRIGGER AS $$
DECLARE
    has_changes boolean;
BEGIN
    CASE TG_OP
        WHEN 'UPDATE' THEN
            -- compared as text because the type json has no equality operator
            SELECT EXISTS (SELECT n::text FROM new_rows n EXCEPT ALL SELECT o::text FROM old_rows o) INTO has_changes;
        WHEN 'INSERT' THEN
            SELECT EXISTS (SELECT FROM new_rows) INTO has_changes;
        WHEN 'DELETE' THEN
            SELECT EXISTS (SELECT FROM old_rows) INTO has_changes;
        ELSE -- TRUNCATE
            has_changes := true;
    END CASE;
    IF has_changes THEN
        PERFORM pg_notify('hasura_table_changed', TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
    t regclass;
    run text := 'FOR EACH STATEMENT EXECUTE FUNCTION public.hasura_table_changed_trigger_func()';
BEGIN
    FOR t IN
        SELECT oid FROM pg_class
        WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') AND NOT relispartition
    LOOP
        EXECUTE format('CREATE OR REPLACE TRIGGER hasura_table_changed_insert AFTER INSERT ON %s REFERENCING NEW TABLE AS new_rows %s', t, run);
        EXECUTE format('CREATE OR REPLACE TRIGGER hasura_table_changed_update AFTER UPDATE ON %s REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows %s', t, run);
        EXECUTE format('CREATE OR REPLACE TRIGGER hasura_table_changed_delete AFTER DELETE ON %s REFERENCING OLD TABLE AS old_rows %s', t, run);
        EXECUTE format('CREATE OR REPLACE TRIGGER hasura_table_changed_truncate AFTER TRUNCATE ON %s %s', t, run);
    END LOOP;
END;
$$;

COMMIT;
