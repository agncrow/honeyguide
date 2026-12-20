"""Database schema for the runtime: runs, the journal, signals, schedules and tenant limits."""

from __future__ import annotations

from honeyguide.core.db import Migration, MigrationSet

__all__ = ["RUNTIME_MIGRATIONS"]

RUNTIME_MIGRATIONS = MigrationSet(
    package="runtime",
    migrations=(
        Migration(
            version=1,
            name="runs_and_journal",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_runs (
                    run_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal {JSON} NOT NULL,
                    account_id TEXT,
                    workflow TEXT NOT NULL,
                    workflow_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'live',
                    input {JSON} NOT NULL,
                    checkpoint {JSON} NOT NULL,
                    result {JSON},
                    error {JSON},
                    pins {JSON} NOT NULL,
                    budget {JSON},
                    usage {JSON} NOT NULL,
                    tags {JSON} NOT NULL,
                    parent_run_id TEXT,
                    idempotency_key TEXT,
                    priority INTEGER NOT NULL DEFAULT 0,
                    wake_at DOUBLE PRECISION,
                    waiting_on {JSON} NOT NULL,
                    signal_pending INTEGER NOT NULL DEFAULT 0,
                    lease_owner TEXT,
                    lease_token BIGINT NOT NULL DEFAULT 0,
                    lease_expires_at DOUBLE PRECISION,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_seq BIGINT NOT NULL DEFAULT 1,
                    created_at DOUBLE PRECISION NOT NULL,
                    started_at DOUBLE PRECISION,
                    ended_at DOUBLE PRECISION,
                    updated_at DOUBLE PRECISION NOT NULL
                )
                """,
                """
                CREATE UNIQUE INDEX IF NOT EXISTS hg_runs_idempotency
                ON hg_runs (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL
                """,
                "CREATE INDEX IF NOT EXISTS hg_runs_queue ON hg_runs (status, wake_at)",
                "CREATE INDEX IF NOT EXISTS hg_runs_tenant ON hg_runs (tenant_id, created_at)",
                "CREATE INDEX IF NOT EXISTS hg_runs_parent ON hg_runs (parent_run_id)",
                """
                CREATE TABLE IF NOT EXISTS hg_journal (
                    run_id TEXT NOT NULL,
                    seq BIGINT NOT NULL,
                    ts DOUBLE PRECISION NOT NULL,
                    type TEXT NOT NULL,
                    visit TEXT,
                    payload {JSON} NOT NULL,
                    PRIMARY KEY (run_id, seq)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS hg_signals (
                    id {SERIAL},
                    run_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    payload {JSON} NOT NULL,
                    dedupe_key TEXT,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    created_at DOUBLE PRECISION NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_signals_run ON hg_signals (run_id, name, consumed)",
                """
                CREATE UNIQUE INDEX IF NOT EXISTS hg_signals_dedupe
                ON hg_signals (run_id, name, dedupe_key) WHERE dedupe_key IS NOT NULL
                """,
                """
                CREATE TABLE IF NOT EXISTS hg_schedules (
                    schedule_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal {JSON} NOT NULL,
                    workflow TEXT NOT NULL,
                    workflow_version TEXT,
                    input {JSON} NOT NULL,
                    cron TEXT,
                    interval_seconds DOUBLE PRECISION,
                    next_fire_at DOUBLE PRECISION NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_id TEXT,
                    created_at DOUBLE PRECISION NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_schedules_due ON hg_schedules (enabled, next_fire_at)",
                """
                CREATE TABLE IF NOT EXISTS hg_tenant_limits (
                    tenant_id TEXT PRIMARY KEY,
                    max_concurrency INTEGER,
                    weight DOUBLE PRECISION NOT NULL DEFAULT 1,
                    paused_until DOUBLE PRECISION
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS hg_graph_versions (
                    workflow TEXT NOT NULL,
                    version TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    description {JSON} NOT NULL,
                    registered_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (workflow, version)
                )
                """,
            ),
            postgres=(
                # The journal is append-only. Deleting is reserved for retention jobs, which
                # must opt in explicitly inside their transaction.
                """
                CREATE OR REPLACE FUNCTION hg_journal_append_only() RETURNS trigger AS $$
                BEGIN
                    IF TG_OP = 'DELETE' AND current_setting('honeyguide.allow_journal_delete', true) = 'on' THEN
                        RETURN OLD;
                    END IF;
                    RAISE EXCEPTION 'hg_journal is append-only (% is not allowed)', TG_OP;
                END;
                $$ LANGUAGE plpgsql
                """,
                "DROP TRIGGER IF EXISTS hg_journal_no_update ON hg_journal",
                """
                CREATE TRIGGER hg_journal_no_update
                BEFORE UPDATE OR DELETE ON hg_journal
                FOR EACH ROW EXECUTE FUNCTION hg_journal_append_only()
                """,
            ),
            sqlite=(
                """
                CREATE TRIGGER IF NOT EXISTS hg_journal_no_update
                BEFORE UPDATE ON hg_journal
                BEGIN
                    SELECT RAISE(ABORT, 'hg_journal is append-only (UPDATE is not allowed)');
                END
                """,
            ),
        ),
        Migration(
            version=2,
            name="ended_runs",
            statements=(
                # Finding the runs that ended since a moment: webhooks and retention.
                "CREATE INDEX IF NOT EXISTS hg_runs_ended ON hg_runs (ended_at)",
            ),
        ),
    ),
)
