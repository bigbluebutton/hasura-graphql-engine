-- Makes Postgres tell the engine which table changed, for
-- HASURA_GRAPHQL_SUBSCRIPTIONS_TABLE_NOTIFY_MIN_INTERVAL (see README.md).
--
-- One notification per statement that really changed rows, for each meeting they belong to, or for
-- all the meetings when the table has no "meetingId". Postgres delivers it only after the commit,
-- and once per transaction for each table and meeting. Safe to run again, for instance after
-- tables were added. The engine uses the triggers that exist when it connects: restart it.
\set ON_ERROR_STOP on
BEGIN;

CREATE OR REPLACE FUNCTION public.hasura_table_changed_trigger_func() RETURNS TRIGGER AS $$
DECLARE
    has_changes boolean;
    meetings text[];
    meeting text;
BEGIN
    IF TG_NARGS > 0 THEN -- the table has "meetingId"
        CASE TG_OP
            WHEN 'UPDATE' THEN
                SELECT array_agg(DISTINCT c."meetingId") INTO meetings FROM (
                    SELECT n."meetingId", n::text FROM new_rows n EXCEPT ALL SELECT o."meetingId", o::text FROM old_rows o
                ) c;
            WHEN 'INSERT' THEN
                SELECT array_agg(DISTINCT n."meetingId") INTO meetings FROM new_rows n;
            WHEN 'DELETE' THEN
                SELECT array_agg(DISTINCT o."meetingId") INTO meetings FROM old_rows o;
        END CASE;
        -- the users of a meeting also see what happens in its breakout rooms
        FOR meeting IN
            SELECT unnest(meetings)
            UNION SELECT b."meetingId" FROM "breakoutRoom" b WHERE b."breakoutRoomMeetingId" = ANY (meetings)
        LOOP
            PERFORM pg_notify('hasura_table_changed', json_build_object(
                'table', TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME,
                'session', CASE WHEN meeting IS NULL THEN '{}'::json ELSE json_build_object('x-hasura-meetingid', meeting) END)::text);
        END LOOP;
        RETURN NULL;
    END IF;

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
        PERFORM pg_notify('hasura_table_changed', json_build_object('table', TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME)::text);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
    t regclass;
    run text;
BEGIN
    FOR t IN
        SELECT oid FROM pg_class
        WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') AND NOT relispartition
    LOOP
        run := format('FOR EACH STATEMENT EXECUTE FUNCTION public.hasura_table_changed_trigger_func(%s)', (
            SELECT quote_literal(attname) FROM pg_attribute WHERE attrelid = t AND attname = 'meetingId' AND NOT attisdropped));
        EXECUTE format('CREATE OR REPLACE TRIGGER hasura_table_changed_insert AFTER INSERT ON %s REFERENCING NEW TABLE AS new_rows %s', t, run);
        EXECUTE format('CREATE OR REPLACE TRIGGER hasura_table_changed_update AFTER UPDATE ON %s REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows %s', t, run);
        EXECUTE format('CREATE OR REPLACE TRIGGER hasura_table_changed_delete AFTER DELETE ON %s REFERENCING OLD TABLE AS old_rows %s', t, run);
        EXECUTE format('CREATE OR REPLACE TRIGGER hasura_table_changed_truncate AFTER TRUNCATE ON %s FOR EACH STATEMENT EXECUTE FUNCTION public.hasura_table_changed_trigger_func()', t);
    END LOOP;
END;
$$;

COMMIT;
