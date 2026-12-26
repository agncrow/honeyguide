"""Database schema for memory: items, their chunks, access lists, the audit trail and erasures.

On Postgres every table has row-level security with ``FORCE``: a statement only sees and
only writes rows of the tenant named by the ``honeyguide.tenant_id`` setting, which
:meth:`honeyguide.core.db.Database.transaction` sets from the caller's scope. The setting
is the second line of defence. Every query in this package also filters by tenant itself.
"""

from __future__ import annotations

from honeyguide.core.db import Migration, MigrationSet

__all__ = ["CONTEXT_MIGRATIONS", "TENANT_TABLES"]

TENANT_TABLES = (
    "hg_memory_items",
    "hg_memory_chunks",
    "hg_memory_acl",
    "hg_memory_events",
    "hg_memory_erasures",
)
"""Tables that hold tenant data. Each has a ``tenant_id`` column and a row-level security policy."""


def _row_level_security(table: str) -> tuple[str, ...]:
    policy = f"{table}_tenant"
    tenant = "current_setting('honeyguide.tenant_id', true)"
    return (
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        f"DROP POLICY IF EXISTS {policy} ON {table}",
        f"CREATE POLICY {policy} ON {table} USING (tenant_id = {tenant}) WITH CHECK (tenant_id = {tenant})",
    )


CONTEXT_MIGRATIONS = MigrationSet(
    package="context",
    migrations=(
        Migration(
            version=1,
            name="memory",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_memory_items (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    layer TEXT NOT NULL,
                    item_key TEXT,
                    version INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL,
                    account_id TEXT,
                    subject_id TEXT,
                    title TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    trust INTEGER NOT NULL,
                    open_access INTEGER NOT NULL DEFAULT 1,
                    acl {JSON} NOT NULL,
                    provenance {JSON} NOT NULL,
                    flags {JSON} NOT NULL,
                    metadata {JSON} NOT NULL,
                    origin TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL,
                    reasons {JSON} NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL,
                    updated_at DOUBLE PRECISION NOT NULL,
                    expires_at DOUBLE PRECISION,
                    invalidated_at DOUBLE PRECISION,
                    reviewed_by TEXT,
                    reviewed_at DOUBLE PRECISION
                )
                """,
                """
                CREATE UNIQUE INDEX IF NOT EXISTS hg_memory_items_key
                    ON hg_memory_items (tenant_id, layer, item_key, version) WHERE item_key IS NOT NULL
                """,
                """
                CREATE UNIQUE INDEX IF NOT EXISTS hg_memory_items_origin
                    ON hg_memory_items (tenant_id, origin) WHERE origin <> ''
                """,
                "CREATE INDEX IF NOT EXISTS hg_memory_items_search ON hg_memory_items (tenant_id, status, layer)",
                "CREATE INDEX IF NOT EXISTS hg_memory_items_subject ON hg_memory_items (tenant_id, subject_id)",
                "CREATE INDEX IF NOT EXISTS hg_memory_items_account ON hg_memory_items (tenant_id, account_id)",
                "CREATE INDEX IF NOT EXISTS hg_memory_items_expiry ON hg_memory_items (tenant_id, expires_at)",
                """
                CREATE TABLE IF NOT EXISTS hg_memory_chunks (
                    id TEXT PRIMARY KEY,
                    item_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    embed_model TEXT NOT NULL DEFAULT '',
                    dims INTEGER NOT NULL DEFAULT 0,
                    embedding_json TEXT
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_memory_chunks_item ON hg_memory_chunks (tenant_id, item_id, seq)",
                """
                CREATE TABLE IF NOT EXISTS hg_memory_acl (
                    item_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    identity TEXT NOT NULL,
                    PRIMARY KEY (item_id, identity)
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_memory_acl_identity ON hg_memory_acl (tenant_id, identity)",
                """
                CREATE TABLE IF NOT EXISTS hg_memory_events (
                    id {SERIAL},
                    tenant_id TEXT NOT NULL,
                    item_id TEXT,
                    ts DOUBLE PRECISION NOT NULL,
                    kind TEXT NOT NULL,
                    actor TEXT NOT NULL DEFAULT '',
                    data {JSON} NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_memory_events_item ON hg_memory_events (tenant_id, item_id, id)",
                """
                CREATE TABLE IF NOT EXISTS hg_memory_erasures (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    subject_hash TEXT NOT NULL,
                    items INTEGER NOT NULL,
                    chunks INTEGER NOT NULL,
                    requested_by TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    erased_at DOUBLE PRECISION NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_memory_erasures_subject ON hg_memory_erasures (tenant_id, subject_hash)",
            ),
            postgres=(
                "ALTER TABLE hg_memory_chunks ADD COLUMN IF NOT EXISTS tsv tsvector",
                "CREATE INDEX IF NOT EXISTS hg_memory_chunks_tsv ON hg_memory_chunks USING gin (tsv)",
                *(statement for table in TENANT_TABLES for statement in _row_level_security(table)),
            ),
        ),
        Migration(
            version=2,
            name="word_index",
            statements=("ALTER TABLE hg_memory_chunks ADD COLUMN word_index TEXT NOT NULL DEFAULT ''",),
        ),
    ),
)
