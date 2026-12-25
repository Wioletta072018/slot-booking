DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'slots_app') THEN
        CREATE ROLE slots_app LOGIN;
    END IF;
END
$$;
ALTER ROLE slots_app PASSWORD :app_password;
-- Also effective behind PgBouncer, where the app can't send these at connect time.
ALTER ROLE slots_app SET statement_timeout = '5s';
ALTER ROLE slots_app SET lock_timeout = '3s';
ALTER ROLE slots_app SET idle_in_transaction_session_timeout = '10s';
-- Needed to read pg_stat_wal_receiver.status when checking read replicas.
GRANT pg_read_all_stats TO slots_app;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO slots_app;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO slots_app;
REVOKE UPDATE, DELETE ON audit_log FROM slots_app;
REVOKE ALL ON alembic_version FROM slots_app;
GRANT SELECT ON alembic_version TO slots_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO slots_app;

-- Tables that later migrations create get the same grants. Default privileges
-- apply per creating role: the one that ran the migrations so far.
DO $$
DECLARE
    migrator text := (SELECT tableowner FROM pg_tables
                       WHERE schemaname = 'public' AND tablename = 'alembic_version');
BEGIN
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
                   'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO slots_app', migrator);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
                   'GRANT USAGE, SELECT ON SEQUENCES TO slots_app', migrator);
END
$$;
