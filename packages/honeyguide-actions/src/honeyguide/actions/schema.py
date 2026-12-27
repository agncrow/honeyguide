"""Database schema for the action plane: the ledger, approvals and throttles."""

from __future__ import annotations

from honeyguide.core.db import Migration, MigrationSet

__all__ = ["ACTION_MIGRATIONS"]

ACTION_MIGRATIONS = MigrationSet(
    package="actions",
    migrations=(
        Migration(
            version=1,
            name="ledger_and_approvals",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_actions (
                    action_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal {JSON} NOT NULL,
                    account_id TEXT,
                    action TEXT NOT NULL,
                    connector TEXT NOT NULL DEFAULT '',
                    object_type TEXT NOT NULL DEFAULT '',
                    record_id TEXT,
                    operation TEXT NOT NULL DEFAULT 'update',
                    state TEXT NOT NULL,
                    proposal {JSON} NOT NULL,
                    proposal_hash TEXT NOT NULL,
                    origin {JSON} NOT NULL,
                    run_id TEXT,
                    workflow TEXT,
                    mode TEXT NOT NULL DEFAULT 'live',
                    risk INTEGER NOT NULL DEFAULT 1,
                    diff {JSON},
                    diff_hash TEXT,
                    decision {JSON},
                    approval_id TEXT,
                    idempotency_key TEXT,
                    receipt {JSON},
                    reasons {JSON} NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    conflicts INTEGER NOT NULL DEFAULT 0,
                    retry_after DOUBLE PRECISION,
                    claim_owner TEXT,
                    claim_expires_at DOUBLE PRECISION,
                    previewed_at DOUBLE PRECISION,
                    ready_at DOUBLE PRECISION,
                    reserved_at DOUBLE PRECISION,
                    wrote_at DOUBLE PRECISION,
                    compensates TEXT,
                    compensated_by TEXT,
                    resolution {JSON},
                    created_at DOUBLE PRECISION NOT NULL,
                    updated_at DOUBLE PRECISION NOT NULL,
                    completed_at DOUBLE PRECISION
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_actions_tenant ON hg_actions (tenant_id, created_at)",
                "CREATE INDEX IF NOT EXISTS hg_actions_tenant_reserved ON hg_actions (tenant_id, reserved_at)",
                "CREATE INDEX IF NOT EXISTS hg_actions_run ON hg_actions (run_id)",
                "CREATE INDEX IF NOT EXISTS hg_actions_state ON hg_actions (state, updated_at)",
                "CREATE INDEX IF NOT EXISTS hg_actions_record ON hg_actions (tenant_id, connector, object_type, record_id)",
                "CREATE INDEX IF NOT EXISTS hg_actions_compensates ON hg_actions (compensates)",
                """
                CREATE TABLE IF NOT EXISTS hg_action_events (
                    id {SERIAL},
                    action_id TEXT NOT NULL,
                    ts DOUBLE PRECISION NOT NULL,
                    stage TEXT NOT NULL,
                    data {JSON} NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_action_events_action ON hg_action_events (action_id, id)",
                """
                CREATE TABLE IF NOT EXISTS hg_approvals (
                    approval_id TEXT PRIMARY KEY,
                    action_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    action TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    rationale TEXT NOT NULL DEFAULT '',
                    risk INTEGER NOT NULL DEFAULT 1,
                    diff {JSON} NOT NULL,
                    diff_hash TEXT NOT NULL,
                    record_version TEXT,
                    reasons {JSON} NOT NULL,
                    provenance {JSON} NOT NULL,
                    approvers {JSON} NOT NULL,
                    required INTEGER NOT NULL DEFAULT 1,
                    decisions {JSON} NOT NULL,
                    batch_key TEXT,
                    requested_by TEXT NOT NULL DEFAULT '',
                    run_id TEXT,
                    requested_at DOUBLE PRECISION NOT NULL,
                    timeout_seconds DOUBLE PRECISION,
                    expires_at DOUBLE PRECISION,
                    decided_at DOUBLE PRECISION,
                    on_timeout TEXT NOT NULL DEFAULT 'expire',
                    escalate_to {JSON} NOT NULL,
                    escalated INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 0
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_approvals_inbox ON hg_approvals (tenant_id, status, requested_at)",
                "CREATE INDEX IF NOT EXISTS hg_approvals_action ON hg_approvals (action_id)",
                "CREATE INDEX IF NOT EXISTS hg_approvals_due ON hg_approvals (status, expires_at)",
                "CREATE INDEX IF NOT EXISTS hg_approvals_batch ON hg_approvals (tenant_id, batch_key, status)",
                """
                CREATE TABLE IF NOT EXISTS hg_approval_delegations (
                    id {SERIAL},
                    tenant_id TEXT NOT NULL,
                    from_identity TEXT NOT NULL,
                    to_identity TEXT NOT NULL,
                    expires_at DOUBLE PRECISION,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at DOUBLE PRECISION NOT NULL
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS hg_approval_delegations_lookup
                ON hg_approval_delegations (tenant_id, to_identity)
                """,
                """
                CREATE TABLE IF NOT EXISTS hg_action_throttles (
                    throttle_key TEXT PRIMARY KEY,
                    until_ts DOUBLE PRECISION NOT NULL,
                    reason TEXT NOT NULL DEFAULT ''
                )
                """,
            ),
            postgres=(
                # The stage log of an action is append-only, like the run journal.
                """
                CREATE OR REPLACE FUNCTION hg_action_events_append_only() RETURNS trigger AS $$
                BEGIN
                    RAISE EXCEPTION 'hg_action_events is append-only (% is not allowed)', TG_OP;
                END;
                $$ LANGUAGE plpgsql
                """,
                "DROP TRIGGER IF EXISTS hg_action_events_no_update ON hg_action_events",
                """
                CREATE TRIGGER hg_action_events_no_update
                BEFORE UPDATE OR DELETE ON hg_action_events
                FOR EACH ROW EXECUTE FUNCTION hg_action_events_append_only()
                """,
            ),
            sqlite=(
                """
                CREATE TRIGGER IF NOT EXISTS hg_action_events_no_update
                BEFORE UPDATE ON hg_action_events
                BEGIN
                    SELECT RAISE(ABORT, 'hg_action_events is append-only (UPDATE is not allowed)');
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS hg_action_events_no_delete
                BEFORE DELETE ON hg_action_events
                BEGIN
                    SELECT RAISE(ABORT, 'hg_action_events is append-only (DELETE is not allowed)');
                END
                """,
            ),
        ),
        Migration(
            version=2,
            name="approval_events",
            statements=(
                # Finding the requests made or decided since a moment, to notify people.
                "CREATE INDEX IF NOT EXISTS hg_approvals_requested ON hg_approvals (requested_at)",
                "CREATE INDEX IF NOT EXISTS hg_approvals_decided ON hg_approvals (decided_at)",
            ),
        ),
        Migration(
            version=3,
            name="retention",
            statements=(
                # Finding the actions that finished before a moment, to prune them.
                "CREATE INDEX IF NOT EXISTS hg_actions_completed ON hg_actions (completed_at)",
            ),
            postgres=(
                # Like the run journal, the stage log lets a retention job delete, when it
                # opts in inside its transaction. Nothing may change an entry.
                """
                CREATE OR REPLACE FUNCTION hg_action_events_append_only() RETURNS trigger AS $$
                BEGIN
                    IF TG_OP = 'DELETE' AND current_setting('honeyguide.allow_journal_delete', true) = 'on' THEN
                        RETURN OLD;
                    END IF;
                    RAISE EXCEPTION 'hg_action_events is append-only (% is not allowed)', TG_OP;
                END;
                $$ LANGUAGE plpgsql
                """,
            ),
        ),
        Migration(
            version=4,
            name="ledger_chain",
            statements=(
                # A hash chain over the stage log, one per tenant, when it is turned on. A
                # link holds hashes only: it stays when a prune removes its stage entry.
                """
                CREATE TABLE IF NOT EXISTS hg_ledger_chain (
                    tenant_id TEXT NOT NULL,
                    seq BIGINT NOT NULL,
                    kind TEXT NOT NULL,
                    ts DOUBLE PRECISION NOT NULL,
                    event_id BIGINT,
                    action_id TEXT,
                    entry_hash TEXT NOT NULL,
                    chain_hash TEXT NOT NULL,
                    key_id TEXT NOT NULL DEFAULT '',
                    detail {JSON},
                    PRIMARY KEY (tenant_id, seq)
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_ledger_chain_event ON hg_ledger_chain (event_id)",
                "CREATE INDEX IF NOT EXISTS hg_ledger_chain_kind ON hg_ledger_chain (tenant_id, kind)",
                """
                CREATE TABLE IF NOT EXISTS hg_ledger_heads (
                    tenant_id TEXT PRIMARY KEY,
                    seq BIGINT NOT NULL,
                    chain_hash TEXT NOT NULL,
                    key_id TEXT NOT NULL DEFAULT '',
                    updated_at DOUBLE PRECISION NOT NULL
                )
                """,
            ),
            postgres=(
                """
                CREATE OR REPLACE FUNCTION hg_ledger_chain_append_only() RETURNS trigger AS $$
                BEGIN
                    RAISE EXCEPTION 'hg_ledger_chain is append-only (% is not allowed)', TG_OP;
                END;
                $$ LANGUAGE plpgsql
                """,
                "DROP TRIGGER IF EXISTS hg_ledger_chain_no_change ON hg_ledger_chain",
                """
                CREATE TRIGGER hg_ledger_chain_no_change
                BEFORE UPDATE OR DELETE ON hg_ledger_chain
                FOR EACH ROW EXECUTE FUNCTION hg_ledger_chain_append_only()
                """,
            ),
            sqlite=(
                """
                CREATE TRIGGER IF NOT EXISTS hg_ledger_chain_no_update
                BEFORE UPDATE ON hg_ledger_chain
                BEGIN
                    SELECT RAISE(ABORT, 'hg_ledger_chain is append-only (UPDATE is not allowed)');
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS hg_ledger_chain_no_delete
                BEFORE DELETE ON hg_ledger_chain
                BEGIN
                    SELECT RAISE(ABORT, 'hg_ledger_chain is append-only (DELETE is not allowed)');
                END
                """,
            ),
        ),
        Migration(
            version=5,
            name="action_writes",
            statements=(
                # How many records an action changes: more than one for Write.several(...).
                "ALTER TABLE hg_actions ADD COLUMN writes INTEGER NOT NULL DEFAULT 1",
            ),
        ),
        Migration(
            version=6,
            name="same_proposals",
            statements=(
                # Finding the actions that ask for exactly the same as a new one.
                "CREATE INDEX IF NOT EXISTS hg_actions_proposal ON hg_actions (tenant_id, proposal_hash)",
            ),
        ),
    ),
)

# On SQLite a prune drops this trigger and puts it back in the same transaction.
SQLITE_NO_DELETE_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS hg_action_events_no_delete
BEFORE DELETE ON hg_action_events
BEGIN
    SELECT RAISE(ABORT, 'hg_action_events is append-only (DELETE is not allowed)');
END
"""
