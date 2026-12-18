-- Runs once when the docker compose Postgres volume is first created.
CREATE EXTENSION IF NOT EXISTS vector;

-- A non-superuser application role. Row-level security policies apply to it,
-- which is how tenant isolation is enforced in storage. Superusers bypass RLS.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'honeyguide_app') THEN
        CREATE ROLE honeyguide_app LOGIN PASSWORD 'honeyguide_app' NOSUPERUSER NOBYPASSRLS;
    END IF;
END
$$;
GRANT ALL ON DATABASE honeyguide TO honeyguide_app;
GRANT ALL ON SCHEMA public TO honeyguide_app;
